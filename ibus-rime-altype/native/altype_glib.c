/* altype_glib: let the Altype Rime plugin redraw when slow rows arrive,
 * and flip the ibus candidate list to vertical while Altype is open.
 *
 * Rime handles one key at a time, and a frontend redraws only after a key.
 * This Lua C module runs inside a GLib-based frontend (ibus-engine-rime):
 *
 *   - install() hooks IBusEngine::process-key-event, so it knows the
 *     engine object that handles keys in this process;
 *   - watch(argv) starts a helper and reads its stdout on the frontend's
 *     own main loop; each "update" line makes that engine handle a tick
 *     key, on the main thread, as if a key came in. Rime's Lua processor
 *     loads the new rows on the tick, and the frontend redraws as usual;
 *   - set_vertical(bool) filters outgoing UpdateLookupTable D-Bus signals
 *     on the engine's connection and sets orientation = VERTICAL while
 *     Altype is open, restoring the user's layout when it closes;
 *   - cancel() stops the helper.
 *
 * No threads, no other process's objects: all of it runs in the engine's
 * process, on its main loop.
 *
 * Build: native/build.sh (gio-2.0 and lua, through pkg-config). Link
 * liblua: librime-lua loads it privately, so its symbols are not global.
 */

#include <signal.h>
#include <string.h>

#include <gio/gio.h>
#include <glib-object.h>
#include <glib.h>
#include <lauxlib.h>
#include <lua.h>

#define TICK_KEYVAL 0xFFE0 /* F35: no keyboard sends it */
#define IBUS_ORIENTATION_VERTICAL 1

static guint key_signal = 0;
static GObject *engine = NULL; /* weak pointer: cleared when it goes away */
static GDBusConnection *filtered_conn = NULL;
static guint filter_id = 0;
static gint force_vertical = 0; /* atomic */
static GPid helper_pid = 0;
static guint helper_watch = 0;
static GIOChannel *helper_out = NULL;
static int ticks = 0;

/* Rewrite outgoing UpdateLookupTable signals to vertical while active.
 * Serialized IBusLookupTable tuple:
 *   0: s ("IBusLookupTable"), 1: a{sv}, 2: u (page_size), 3: u (cursor_pos),
 *   4: b (cursor_visible), 5: b (round), 6: i (orientation), 7: av, 8: av.
 */
static GDBusMessage *on_dbus_message(GDBusConnection *conn, GDBusMessage *msg,
                                     gboolean incoming, gpointer data) {
  (void)conn;
  (void)data;
  if (incoming || !g_atomic_int_get(&force_vertical)) return msg;
  if (g_dbus_message_get_message_type(msg) != G_DBUS_MESSAGE_TYPE_SIGNAL) return msg;
  const gchar *member = g_dbus_message_get_member(msg);
  if (!member || strcmp(member, "UpdateLookupTable") != 0) return msg;

  GVariant *body = g_dbus_message_get_body(msg);
  if (!body || !g_variant_is_of_type(body, G_VARIANT_TYPE("(vb)"))) return msg;

  GVariant *v_table = g_variant_get_child_value(body, 0);
  GVariant *table = g_variant_get_variant(v_table);
  gboolean visible = FALSE;
  g_variant_get_child(body, 1, "b", &visible);
  g_variant_unref(v_table);

  if (!g_variant_is_of_type(table, G_VARIANT_TYPE_TUPLE) || g_variant_n_children(table) < 7) {
    g_variant_unref(table);
    return msg;
  }

  GVariant *v_name = g_variant_get_child_value(table, 0);
  GVariant *v_orient = g_variant_get_child_value(table, 6);
  gboolean is_table = g_variant_is_of_type(v_name, G_VARIANT_TYPE_STRING) &&
                      strcmp(g_variant_get_string(v_name, NULL), "IBusLookupTable") == 0 &&
                      g_variant_is_of_type(v_orient, G_VARIANT_TYPE_INT32);
  gboolean already_vertical = is_table && g_variant_get_int32(v_orient) == IBUS_ORIENTATION_VERTICAL;
  g_variant_unref(v_name);
  g_variant_unref(v_orient);

  if (!is_table || already_vertical) {
    g_variant_unref(table);
    return msg;
  }

  gsize n = g_variant_n_children(table);
  GVariant **children = g_new(GVariant *, n);
  for (gsize i = 0; i < n; i++) {
    children[i] = (i == 6) ? g_variant_new_int32(IBUS_ORIENTATION_VERTICAL)
                           : g_variant_get_child_value(table, i);
  }
  GVariant *new_table = g_variant_new_tuple(children, n);
  for (gsize i = 0; i < n; i++) {
    if (i != 6) g_variant_unref(children[i]);
  }
  g_free(children);
  g_variant_unref(table);

  GDBusMessage *copy = g_dbus_message_copy(msg, NULL);
  if (!copy) {
    g_variant_unref(new_table);
    return msg;
  }
  g_dbus_message_set_body(copy, g_variant_new("(vb)", new_table, visible));
  g_object_unref(msg);
  return copy;
}

static void attach_filter(GObject *eng) {
  GDBusConnection *conn = NULL;
  g_object_get(eng, "connection", &conn, NULL);
  if (!conn) return;
  if (conn == filtered_conn) {
    g_object_unref(conn);
    return;
  }
  if (filtered_conn && filter_id) {
    g_dbus_connection_remove_filter(filtered_conn, filter_id);
    g_object_remove_weak_pointer(G_OBJECT(filtered_conn), (gpointer *)&filtered_conn);
    filter_id = 0;
  }
  filtered_conn = conn;
  g_object_add_weak_pointer(G_OBJECT(filtered_conn), (gpointer *)&filtered_conn);
  filter_id = g_dbus_connection_add_filter(filtered_conn, on_dbus_message, NULL, NULL);
  g_object_unref(conn);
}

static gboolean on_key(GSignalInvocationHint *hint, guint n, const GValue *params, gpointer data) {
  (void)hint;
  (void)data;
  if (n > 0 && G_VALUE_HOLDS_OBJECT(&params[0])) {
    GObject *instance = g_value_get_object(&params[0]);
    if (instance != engine) {
      if (engine) g_object_remove_weak_pointer(engine, (gpointer *)&engine);
      engine = instance;
      if (engine) {
        g_object_add_weak_pointer(engine, (gpointer *)&engine);
        attach_filter(engine);
      }
    }
  }
  return TRUE; /* stay installed */
}

static void tick(void) {
  if (!engine || !key_signal) return;
  gboolean handled = FALSE;
  ticks++;
  g_signal_emit(engine, key_signal, 0, (guint)TICK_KEYVAL, (guint)0, (guint)0, &handled);
}

static void stop_helper(void) {
  if (helper_watch) {
    g_source_remove(helper_watch);
    helper_watch = 0;
  }
  if (helper_out) {
    g_io_channel_shutdown(helper_out, FALSE, NULL);
    g_io_channel_unref(helper_out);
    helper_out = NULL;
  }
  if (helper_pid) {
    kill(helper_pid, SIGTERM);
    helper_pid = 0; /* the child watch reaps it */
  }
}

static gboolean on_helper_output(GIOChannel *ch, GIOCondition cond, gpointer data) {
  (void)data;
  if (cond & G_IO_IN) {
    gchar *line = NULL;
    gsize len = 0;
    GIOStatus st;
    while ((st = g_io_channel_read_line(ch, &line, &len, NULL, NULL)) == G_IO_STATUS_NORMAL) {
      gboolean update = line && g_str_has_prefix(line, "update");
      g_free(line);
      line = NULL;
      if (update) tick();
    }
    if (st == G_IO_STATUS_AGAIN) return TRUE;
  }
  /* EOF or error: the helper is done */
  helper_watch = 0;
  if (helper_out) {
    g_io_channel_unref(helper_out);
    helper_out = NULL;
  }
  helper_pid = 0;
  return FALSE;
}

static void on_child_exit(GPid pid, gint status, gpointer data) {
  (void)status;
  (void)data;
  g_spawn_close_pid(pid);
}

/* altype_glib.install() -> true if this process runs IBus engines */
static int l_install(lua_State *L) {
  GType type = g_type_from_name("IBusEngine");
  if (!type) {
    lua_pushboolean(L, 0);
    return 1;
  }
  if (!key_signal) {
    key_signal = g_signal_lookup("process-key-event", type);
    if (key_signal) g_signal_add_emission_hook(key_signal, 0, on_key, NULL, NULL);
  }
  lua_pushboolean(L, key_signal != 0);
  return 1;
}

/* altype_glib.watch({argv...}) -> true if the helper started */
static int l_watch(lua_State *L) {
  luaL_checktype(L, 1, LUA_TTABLE);
  stop_helper();
  int n = (int)luaL_len(L, 1);
  gchar **argv = g_new0(gchar *, n + 1);
  for (int i = 0; i < n; i++) {
    lua_rawgeti(L, 1, i + 1);
    argv[i] = g_strdup(luaL_checkstring(L, -1));
    lua_pop(L, 1);
  }
  gint out_fd = -1;
  GError *err = NULL;
  gboolean ok = g_spawn_async_with_pipes(NULL, argv, NULL, G_SPAWN_SEARCH_PATH | G_SPAWN_DO_NOT_REAP_CHILD,
                                         NULL, NULL, &helper_pid, NULL, &out_fd, NULL, &err);
  g_strfreev(argv);
  if (!ok) {
    lua_pushnil(L);
    lua_pushstring(L, err ? err->message : "spawn failed");
    g_clear_error(&err);
    return 2;
  }
  g_child_watch_add(helper_pid, on_child_exit, NULL);
  helper_out = g_io_channel_unix_new(out_fd);
  g_io_channel_set_close_on_unref(helper_out, TRUE);
  g_io_channel_set_flags(helper_out, G_IO_FLAG_NONBLOCK, NULL);
  helper_watch = g_io_add_watch(helper_out, G_IO_IN | G_IO_HUP | G_IO_ERR, on_helper_output, NULL);
  lua_pushboolean(L, 1);
  return 1;
}

static int l_set_vertical(lua_State *L) {
  g_atomic_int_set(&force_vertical, lua_toboolean(L, 1) ? 1 : 0);
  return 0;
}

static int l_cancel(lua_State *L) {
  (void)L;
  stop_helper();
  return 0;
}

/* altype_glib.stats() -> ticks sent, engine known */
static int l_stats(lua_State *L) {
  lua_pushinteger(L, ticks);
  lua_pushboolean(L, engine != NULL);
  return 2;
}

static const luaL_Reg FUNCS[] = {{"install", l_install},
                                 {"watch", l_watch},
                                 {"set_vertical", l_set_vertical},
                                 {"cancel", l_cancel},
                                 {"stats", l_stats},
                                 {NULL, NULL}};

int luaopen_altype_glib(lua_State *L) {
  luaL_newlib(L, FUNCS);
  lua_pushinteger(L, TICK_KEYVAL);
  lua_setfield(L, -2, "tick_keyval");
  return 1;
}
