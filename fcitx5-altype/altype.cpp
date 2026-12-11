// altype's fcitx5 front end: a module that runs beside any input method.
//
// It only does what has to happen inside fcitx5:
//   - catch the keys `altype serve` names (bindings), none built in,
//   - read the text around the cursor: the composing text (Rime's), the
//     app's surrounding text, or its own copy of typed keys (terminals),
//   - send that to the daemon without blocking, and draw the View it sends,
//   - apply the Edit when you pick a row.
// Which text a list is about, the rows, and everything else live in the
// daemon (src/altype/daemon.py describes the protocol).
#include <fcitx-utils/event.h>
#include <fcitx-utils/event.h> // eventloopinterface.h is fcitx5 5.1.8+; event.h works on 5.1.7 too
#include <fcitx-utils/key.h>
#include <fcitx-utils/log.h>
#include <fcitx-utils/utf8.h>
#include <fcitx/addonfactory.h>
#include <fcitx/addoninstance.h>
#include <fcitx/addonmanager.h>
#include <fcitx/candidatelist.h>
#include <fcitx/event.h>
#include <fcitx/inputcontext.h>
#include <fcitx/inputpanel.h>
#include <fcitx/instance.h>
#include <fcitx/surroundingtext.h>
#include <fcitx/text.h>
#include <fcitx/userinterface.h>
#include <json-c/json.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include <clipboard_public.h>

#include "windowinfo.h"

namespace {

constexpr size_t kMaxBefore = 2000; // characters of text sent to the daemon
constexpr int kVersion = 1;

using U32 = std::vector<uint32_t>;
using Clock = std::chrono::steady_clock;

U32 toU32(const std::string &s) {
    U32 out;
    for (uint32_t c : fcitx::utf8::MakeUTF8CharRange(s)) {
        out.push_back(c);
    }
    return out;
}

std::string toUTF8(const U32 &v, size_t from, size_t to) {
    std::string out;
    for (size_t i = from; i < to && i < v.size(); i++) {
        out += fcitx::utf8::UCS4ToUTF8(v[i]);
    }
    return out;
}

std::string socketPath() {
    if (const char *env = std::getenv("ALTYPE_SOCK"); env && *env) {
        return env;
    }
    if (const char *xdg = std::getenv("XDG_RUNTIME_DIR"); xdg && *xdg) {
        return std::string(xdg) + "/altype.sock";
    }
    return "/run/user/" + std::to_string(getuid()) + "/altype.sock";
}

// ---- JSON helpers -----------------------------------------------------------

json_object *get(json_object *obj, const char *key) {
    json_object *val = nullptr;
    if (obj && json_object_object_get_ex(obj, key, &val)) {
        return val;
    }
    return nullptr;
}

std::string str(json_object *obj, const char *key) {
    json_object *val = get(obj, key);
    return val && json_object_is_type(val, json_type_string) ? json_object_get_string(val) : "";
}

bool boolean(json_object *obj, const char *key) {
    json_object *val = get(obj, key);
    return val && json_object_get_boolean(val);
}

int integer(json_object *obj, const char *key) {
    json_object *val = get(obj, key);
    return val ? json_object_get_int(val) : 0;
}

void put(json_object *obj, const char *key, const std::string &value) {
    json_object_object_add(obj, key, json_object_new_string(value.c_str()));
}

// One request line: {"v": 1, "method": ..., "params": ...}. Takes `params`.
std::string requestLine(const std::string &method, json_object *params) {
    json_object *req = json_object_new_object();
    json_object_object_add(req, "v", json_object_new_int(kVersion));
    put(req, "method", method);
    json_object_object_add(req, "params", params ? params : json_object_new_object());
    std::string line = json_object_to_json_string_ext(req, JSON_C_TO_STRING_PLAIN) + std::string("\n");
    json_object_put(req);
    return line;
}

// Connects and writes one line. Returns the socket, or -1.
int sendLine(const std::string &line) {
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        return -1;
    }
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    std::string path = socketPath();
    std::strncpy(addr.sun_path, path.c_str(), sizeof(addr.sun_path) - 1);
    if (connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) < 0 ||
        write(fd, line.data(), line.size()) != static_cast<ssize_t>(line.size())) {
        close(fd);
        return -1;
    }
    return fd;
}

// A blocking call with a short timeout, for bindings only: the daemon
// answers those at once from memory.
json_object *callNow(const std::string &method, int timeoutMs) {
    int fd = sendLine(requestLine(method, nullptr));
    if (fd < 0) {
        return nullptr;
    }
    std::string buf;
    auto end = Clock::now() + std::chrono::milliseconds(timeoutMs);
    while (buf.find('\n') == std::string::npos) {
        int left = std::chrono::duration_cast<std::chrono::milliseconds>(end - Clock::now()).count();
        pollfd p{fd, POLLIN, 0};
        if (left <= 0 || poll(&p, 1, left) <= 0) {
            break;
        }
        char chunk[8192];
        ssize_t n = read(fd, chunk, sizeof(chunk));
        if (n <= 0) {
            break;
        }
        buf.append(chunk, n);
    }
    close(fd);
    json_object *root = json_tokener_parse(buf.c_str());
    if (!root || !boolean(root, "ok")) {
        if (root) {
            json_object_put(root);
        }
        return nullptr;
    }
    json_object *result = json_object_get(get(root, "result"));
    json_object_put(root);
    return result;
}

// A style is "" or words: "bold", "italic", "underline", "strike".
fcitx::TextFormatFlags styleFlags(const std::string &style) {
    fcitx::TextFormatFlags flags = fcitx::TextFormatFlag::NoFlag;
    size_t pos = 0;
    while (pos < style.size()) {
        size_t end = style.find(' ', pos);
        std::string word = style.substr(pos, end - pos);
        if (word == "bold") {
            flags |= fcitx::TextFormatFlag::Bold;
        } else if (word == "italic") {
            flags |= fcitx::TextFormatFlag::Italic;
        } else if (word == "underline") {
            flags |= fcitx::TextFormatFlag::Underline;
        } else if (word == "strike") {
            flags |= fcitx::TextFormatFlag::Strike;
        }
        if (end == std::string::npos) {
            break;
        }
        pos = end + 1;
    }
    return flags;
}

// One line: [["text", "style"], ...], appended to `text`.
void appendLine(fcitx::Text &text, json_object *line) {
    for (size_t j = 0; line && j < json_object_array_length(line); j++) {
        json_object *segment = json_object_array_get_idx(line, j);
        json_object *part = json_object_array_get_idx(segment, 0);
        json_object *style = json_object_array_get_idx(segment, 1);
        text.append(part ? json_object_get_string(part) : "", styleFlags(style ? json_object_get_string(style) : ""));
    }
}

// Lines: [[["text", "style"], ...], ...], one under another.
fcitx::Text styledLines(json_object *lines) {
    fcitx::Text text;
    for (size_t i = 0; lines && i < json_object_array_length(lines); i++) {
        if (i > 0) {
            text.append("\n");
        }
        appendLine(text, json_object_array_get_idx(lines, i));
    }
    return text;
}

fcitx::KeyList keyList(json_object *arr) {
    fcitx::KeyList keys;
    if (arr && json_object_is_type(arr, json_type_array)) {
        for (size_t i = 0; i < json_object_array_length(arr); i++) {
            fcitx::Key key(json_object_get_string(json_object_array_get_idx(arr, i)));
            if (key.isValid()) {
                keys.push_back(key);
            }
        }
    }
    return keys;
}

// ---- what the daemon sends ----------------------------------------------------

// The keys from `bindings`: which open which plugin's list, and the ones
// used inside a list (pick, more, close, ...).
struct Bindings {
    std::vector<std::pair<std::string, fcitx::KeyList>> open;
    std::map<std::string, fcitx::KeyList> keys;
    std::vector<std::string> labels; // pick-label keys as text, in order
    bool inheritLabels = true;       // true: keep active IM's candidate labels when available

    bool has(const std::string &action, const fcitx::Key &key) const {
        auto it = keys.find(action);
        return it != keys.end() && key.checkKeyList(it->second);
    }
    std::string opener(const fcitx::Key &key) const {
        for (const auto &[name, list] : open) {
            if (key.checkKeyList(list)) {
                return name;
            }
        }
        return "";
    }
};

struct Row {
    std::string id;
    std::string label;     // the key that picks it ("1"), for matching keys
    std::string drawLabel; // how the label is drawn ("１ ")
    std::string kind; // keep, candidate, info, action, status
    bool pickable = false;
    int page = 0; // the page it is on; -1: on every page (the key hints)
    fcitx::Text text;
    fcitx::Text comment;
};

class RowWord : public fcitx::CandidateWord {
public:
    RowWord(fcitx::Text text, fcitx::Text comment, std::function<void()> onSelect)
        : CandidateWord(std::move(text)), onSelect_(std::move(onSelect)) {
#if ALTYPE_FCITX5_VERSION >= 50109
        setComment(std::move(comment));
#else
        // Before fcitx5 5.1.9 a word has no comment: show it after the text.
        if (!comment.empty()) {
            fcitx::Text joined = this->text();
            joined.append("  ");
            for (size_t i = 0; i < comment.size(); i++) {
                joined.append(comment.stringAt(i), comment.formatAt(i));
            }
            setText(std::move(joined));
        }
#endif
    }
    void select(fcitx::InputContext *) const override { onSelect_(); }

private:
    std::function<void()> onSelect_;
};

// Keeps Rime's own list alive while ours is shown, so Esc can bring it back.
class ForwardingList : public fcitx::CandidateList {
public:
    explicit ForwardingList(std::shared_ptr<fcitx::CandidateList> inner) : inner_(std::move(inner)) {
        setPageable(inner_->toPageable());
        setBulk(inner_->toBulk());
        setCursorMovable(inner_->toCursorMovable());
#if ALTYPE_FCITX5_VERSION >= 50109
        setCursorModifiable(inner_->toCursorModifiable());
        setBulkCursor(inner_->toBulkCursor());
#endif
#if ALTYPE_FCITX5_VERSION >= 50110
        setActionable(inner_->toActionable());
#endif
    }
    const fcitx::Text &label(int idx) const override { return inner_->label(idx); }
    const fcitx::CandidateWord &candidate(int idx) const override { return inner_->candidate(idx); }
    int size() const override { return inner_->size(); }
    int cursorIndex() const override { return inner_->cursorIndex(); }
    fcitx::CandidateLayoutHint layoutHint() const override { return inner_->layoutHint(); }

private:
    std::shared_ptr<fcitx::CandidateList> inner_;
};

// What was read when the list opened, so an Edit can be applied.
struct Context {
    bool beforeFromApp = false; // else from our own copy of typed keys
    std::string composing, before, selection;
    std::string primary;   // selected elsewhere since you last typed
    std::string clipboard; // copied since you last typed (the daemon decides if it is used)
    int selectionOffset = 0; // relative to the cursor
    unsigned selectionSize = 0;
};

// ---- the module ---------------------------------------------------------------

class Altype : public fcitx::AddonInstance {
public:
    explicit Altype(fcitx::Instance *instance) : instance_(instance) {
        windows_ = std::make_unique<WindowInfo>(instance_->addonManager().addon("wayland"));
        clipboard_ = instance_->addonManager().addon("clipboard");
        handlers_.emplace_back(instance_->watchEvent(
            fcitx::EventType::InputContextKeyEvent, fcitx::EventWatcherPhase::PreInputMethod,
            [this](fcitx::Event &event) { onKey(static_cast<fcitx::KeyEvent &>(event)); }));
        // Keys that reach this phase were not used by the input method, so
        // they go to the app. Keep a copy for apps without surrounding text.
        handlers_.emplace_back(instance_->watchEvent(
            fcitx::EventType::InputContextKeyEvent, fcitx::EventWatcherPhase::PostInputMethod,
            [this](fcitx::Event &event) { trackTyped(static_cast<fcitx::KeyEvent &>(event)); }));
        handlers_.emplace_back(instance_->watchEvent(
            fcitx::EventType::InputContextCommitString, fcitx::EventWatcherPhase::Default,
            [this](fcitx::Event &event) {
                auto &commit = static_cast<fcitx::CommitStringEvent &>(event);
                if (isSecret(commit.inputContext())) {
                    typed_.clear();
                    return;
                }
                for (uint32_t c : toU32(commit.text())) {
                    typed_.push_back(c);
                }
                sawTyping(commit.inputContext()); // typing (Rime's too)
            }));
        handlers_.emplace_back(instance_->watchEvent(
            fcitx::EventType::InputContextFocusIn, fcitx::EventWatcherPhase::Default,
            [this](fcitx::Event &event) {
                typed_.clear();
                sawTyping(static_cast<fcitx::InputContextEvent &>(event).inputContext());
            }));
        handlers_.emplace_back(instance_->watchEvent(
            fcitx::EventType::InputContextFocusOut, fcitx::EventWatcherPhase::Default,
            [this](fcitx::Event &event) {
                flushPendingEdit();
                typed_.clear();
                if (shown_) {
                    hide(static_cast<fcitx::InputContextEvent &>(event).inputContext(), "focus");
                }
            }));
        handlers_.emplace_back(instance_->watchEvent(
            fcitx::EventType::GlobalConfigReloaded, fcitx::EventWatcherPhase::Default,
            [this](fcitx::Event &) { loadBindings(true); }));
        loadBindings(true);
        FCITX_INFO() << "altype: loaded";
    }

    ~Altype() override {
        cancelReply();
        oldReplyIO_.reset();
    }

    void reloadConfig() override { loadBindings(true); }

private:
    // ---- bindings ----

    // Asks the daemon for the keys. Retries at most every 5 seconds while
    // it is not running, so a key press never waits on a dead socket.
    void loadBindings(bool force) {
        if (!force && Clock::now() - lastTry_ < std::chrono::seconds(5)) {
            return;
        }
        lastTry_ = Clock::now();
        json_object *result = callNow("bindings", 300);
        if (!result) {
            return;
        }
        Bindings b;
        if (json_object *open = get(result, "open"); open && json_object_is_type(open, json_type_object)) {
            json_object_object_foreach(open, name, keys) {
                b.open.emplace_back(name, keyList(keys));
            }
        }
        if (json_object *keys = get(result, "keys"); keys && json_object_is_type(keys, json_type_object)) {
            json_object_object_foreach(keys, action, list) {
                b.keys[action] = keyList(list);
                if (std::string(action) == "pick-label") {
                    for (size_t i = 0; i < json_object_array_length(list); i++) {
                        b.labels.push_back(json_object_get_string(json_object_array_get_idx(list, i)));
                    }
                }
            }
        }
        if (json_object *il = get(result, "inherit_labels"); il && json_object_is_type(il, json_type_boolean)) {
            b.inheritLabels = json_object_get_boolean(il);
        }
        json_object_put(result);
        bindings_ = std::move(b);
        loaded_ = true;
    }

    // ---- keys ----

    // Password and other sensitive fields: never read, remember, or open there.
    static bool isSecret(fcitx::InputContext *ic) {
        return ic->capabilityFlags().testAny(fcitx::CapabilityFlag::PasswordOrSensitive);
    }

    static std::string composingText(fcitx::InputContext *ic) {
        auto &panel = ic->inputPanel();
        // The client preedit has the converted text (睡); the panel preedit
        // may only have the raw keys (ㄕㄨㄟˋ).
        std::string text = panel.clientPreedit().toString();
        return text.empty() ? panel.preedit().toString() : text;
    }

    void onKey(fcitx::KeyEvent &keyEvent) {
        if (!keyEvent.isRelease()) {
            flushPendingEdit(); // the key must come after the edit
        }
        if (keyEvent.isRelease()) {
            // Rime redraws its own list on every event, releases included.
            if (shown_) {
                keyEvent.filterAndAccept();
            }
            return;
        }
        if (!loaded_) {
            loadBindings(false);
        }
        auto *ic = keyEvent.inputContext();
        if (isSecret(ic)) {
            typed_.clear();
            if (shown_) {
                hide(ic, "focus");
            }
            return; // the key goes to the app
        }
        const auto &key = keyEvent.key();
        const std::string opener = bindings_.opener(key);

        if (!shown_) {
            if (!opener.empty()) {
                open(ic, opener);
                keyEvent.filterAndAccept();
            }
            return;
        }

        if (!opener.empty()) {
            // Its own key closes a list; another plugin's key opens that one.
            bool same = opener == openedBy_;
            hide(ic, "key");
            if (!same) {
                open(ic, opener);
            }
            keyEvent.filterAndAccept();
            return;
        }
        if (inputActive_) {
            handleInputKey(keyEvent);
            return;
        }
        if (bindings_.has("close", key)) {
            hide(ic, "esc");
        } else if (bindings_.has("down", key) || bindings_.has("up", key)) {
            move(ic, bindings_.has("down", key) ? 1 : -1);
        } else if (bindings_.has("page-down", key) || bindings_.has("page-up", key)) {
            turnPage(ic, bindings_.has("page-down", key) ? 1 : -1);
        } else if (bindings_.has("more", key) || bindings_.has("less", key)) {
            if (int idx = highlighted(ic); idx >= 0) {
                json_object *params = sessionParams();
                put(params, "row", rows_[idx].id);
                request(ic, bindings_.has("more", key) ? "more" : "less", params);
            }
        } else if (bindings_.has("pick", key)) {
            pick(ic, highlighted(ic));
        } else if (bindings_.has("keep", key) && hasRow("keep")) {
            pickId(ic, "keep");
        } else if (int idx = labelled(key); idx >= 0) {
            pick(ic, idx);
        } else {
            // Any other key: give the panel back and keep typing.
            hide(ic, "typing");
            return;
        }
        keyEvent.filterAndAccept();
    }

    void handleInputKey(fcitx::KeyEvent &keyEvent) {
        auto *ic = keyEvent.inputContext();
        const auto &key = keyEvent.key();
        bool edited = false;
        if (bindings_.has("close", key)) {
            hide(ic, "esc");
        } else if (inputLive_ && (bindings_.has("down", key) || bindings_.has("up", key))) {
            move(ic, bindings_.has("down", key) ? 1 : -1);
        } else if (inputLive_ && (bindings_.has("page-down", key) || bindings_.has("page-up", key))) {
            turnPage(ic, bindings_.has("page-down", key) ? 1 : -1);
        } else if (inputLive_ && bindings_.has("pick", key)) {
            if (int idx = highlighted(ic); idx >= 0 && rows_[idx].pickable) {
                pick(ic, idx);
            }
        } else if (inputLive_ && labelled(key) >= 0) {
            pick(ic, labelled(key));
        } else if (key.check(FcitxKey_Return) || key.check(FcitxKey_KP_Enter)) {
            submit(ic);
        } else if (key.isModifier()) {
            // Eat bare modifiers so nothing leaks to the app.
        } else if (key.check(FcitxKey_BackSpace)) {
            if (inputCursor_ > 0) {
                inputBuf_.erase(inputBuf_.begin() + static_cast<ptrdiff_t>(--inputCursor_));
                edited = true;
            }
        } else if (key.check(FcitxKey_Delete)) {
            if (inputCursor_ < inputBuf_.size()) {
                inputBuf_.erase(inputBuf_.begin() + static_cast<ptrdiff_t>(inputCursor_));
                edited = true;
            }
        } else if (key.check(FcitxKey_Left)) {
            if (inputCursor_ > 0) {
                --inputCursor_;
                updateInputUI(ic);
            }
        } else if (key.check(FcitxKey_Right)) {
            if (inputCursor_ < inputBuf_.size()) {
                ++inputCursor_;
                updateInputUI(ic);
            }
        } else if (key.check(FcitxKey_Home) || key.check(fcitx::Key(FcitxKey_a, fcitx::KeyState::Ctrl))) {
            inputCursor_ = 0;
            updateInputUI(ic);
        } else if (key.check(FcitxKey_End) || key.check(fcitx::Key(FcitxKey_e, fcitx::KeyState::Ctrl))) {
            inputCursor_ = inputBuf_.size();
            updateInputUI(ic);
        } else if (key.check(fcitx::Key(FcitxKey_u, fcitx::KeyState::Ctrl))) {
            if (inputCursor_ > 0) {
                inputBuf_.erase(inputBuf_.begin(), inputBuf_.begin() + static_cast<ptrdiff_t>(inputCursor_));
                inputCursor_ = 0;
                edited = true;
            }
        } else if (key.check(fcitx::Key(FcitxKey_w, fcitx::KeyState::Ctrl))) {
            size_t pos = inputCursor_;
            while (pos > 0 && inputBuf_[pos - 1] == ' ') {
                --pos;
            }
            while (pos > 0 && inputBuf_[pos - 1] != ' ') {
                --pos;
            }
            if (pos < inputCursor_) {
                inputBuf_.erase(inputBuf_.begin() + static_cast<ptrdiff_t>(pos),
                                inputBuf_.begin() + static_cast<ptrdiff_t>(inputCursor_));
                inputCursor_ = pos;
                edited = true;
            }
        } else if (!key.states().test(fcitx::KeyState::Ctrl) && !key.states().test(fcitx::KeyState::Alt) &&
                   !key.states().test(fcitx::KeyState::Super)) {
            uint32_t c = fcitx::Key::keySymToUnicode(key.sym());
            if (c >= 0x20 && c != 0x7f) {
                inputBuf_.insert(inputBuf_.begin() + static_cast<ptrdiff_t>(inputCursor_++), c);
                edited = true;
            }
        }
        if (edited) {
            updateInputUI(ic);
            if (inputLive_) {
                sendChange(ic);
            }
        }
        keyEvent.filterAndAccept();
    }

    fcitx::Text inputPreedit() const {
        fcitx::Text preedit;
        preedit.append(toUTF8(inputBuf_, 0, inputBuf_.size()));
        preedit.setCursor(static_cast<int>(toUTF8(inputBuf_, 0, inputCursor_).size()));
        return preedit;
    }

    void updateInputUI(fcitx::InputContext *ic) {
        ic->inputPanel().setPreedit(inputPreedit());
        ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
    }

    void submit(fcitx::InputContext *ic) {
        json_object *params = sessionParams();
        put(params, "text", toUTF8(inputBuf_, 0, inputBuf_.size()));
        request(ic, "submit", params);
    }

    void sendChange(fcitx::InputContext *ic) {
        json_object *params = sessionParams();
        put(params, "text", toUTF8(inputBuf_, 0, inputBuf_.size()));
        request(ic, "change", params);
    }

    void clearInput() {
        inputActive_ = false;
        inputLive_ = false;
        inputPrompt_.clear();
        inputBuf_.clear();
        inputCursor_ = 0;
    }

    // The row whose label is the pick-label key pressed, or -1.
    int labelled(const fcitx::Key &key) const {
        auto it = bindings_.keys.find("pick-label");
        if (it == bindings_.keys.end()) {
            return -1;
        }
        for (size_t i = 0; i < it->second.size() && i < bindings_.labels.size(); i++) {
            if (key.check(it->second[i])) {
                // Labels start again on each page: look only at this one.
                for (int r : shownRows_) {
                    if (rows_[r].label == bindings_.labels[i]) {
                        return r;
                    }
                }
            }
        }
        return -1;
    }

    bool hasRow(const std::string &id) const {
        return std::any_of(rows_.begin(), rows_.end(), [&](const Row &r) { return r.id == id; });
    }

    // The highlighted row, as an index into rows_ (not into the page), or -1.
    int highlighted(fcitx::InputContext *ic) const {
        auto list = ic->inputPanel().candidateList();
        int idx = list ? list->cursorIndex() : -1;
        return idx >= 0 && idx < static_cast<int>(shownRows_.size()) ? shownRows_[idx] : -1;
    }

    // Moves the highlight to the next row you can pick, across pages, and
    // around from the last row to the first.
    void move(fcitx::InputContext *ic, int step) {
        const int n = static_cast<int>(rows_.size());
        int at = highlighted(ic);
        for (int i = 0; i < n; i++) {
            at = ((at < 0 ? (step > 0 ? -1 : 0) : at) + step + n) % n;
            if (rows_[at].pickable && rows_[at].page >= 0) {
                highlightId_ = rows_[at].id;
                showPage(ic);
                return;
            }
        }
    }

    // Shows the first row you can pick on the next (+1) or previous (-1)
    // page. It stops at the first and the last page.
    void turnPage(fcitx::InputContext *ic, int step) {
        int at = highlighted(ic);
        const int page = (at >= 0 ? rows_[at].page : 0) + step;
        for (const auto &row : rows_) {
            if (row.page == page && row.pickable) {
                highlightId_ = row.id;
                showPage(ic);
                return;
            }
        }
    }

    // ---- reading the text ----

    // The primary selection: the text last selected in any app.
    std::string primary(fcitx::InputContext *ic) const {
        if (!clipboard_ || !ic) {
            return "";
        }
        return clipboard_->call<fcitx::IClipboard::primary>(ic);
    }

    std::string clipboardText(fcitx::InputContext *ic) const {
        if (!clipboard_ || !ic) {
            return "";
        }
        return clipboard_->call<fcitx::IClipboard::clipboard>(ic);
    }

    // Remembers the selections as they are while you type, so only newer
    // ones count as "just selected".
    void sawTyping(fcitx::InputContext *ic) {
        seenPrimary_ = primary(ic);
        seenClipboard_ = clipboardText(ic);
    }

    static std::string capped(const std::string &text) {
        U32 v = toU32(text);
        return toUTF8(v, 0, std::min(v.size(), kMaxBefore));
    }

    void readContext(fcitx::InputContext *ic) {
        context_ = Context();
        context_.composing = composingText(ic);
        // Only a selection made since you last typed: the primary selection
        // stays set long after, and old text should not come back.
        if (std::string now = primary(ic); now != seenPrimary_) {
            context_.primary = capped(now);
            seenPrimary_ = now; // once: the next list is about your typing again
        }
        if (std::string now = clipboardText(ic); now != seenClipboard_) {
            context_.clipboard = capped(now);
            seenClipboard_ = now;
        }
        const auto &st = ic->surroundingText();
        // Some apps (terminals) claim support but always send empty text.
        if (ic->capabilityFlags().test(fcitx::CapabilityFlag::SurroundingText) && st.isValid() &&
            !st.text().empty()) {
            context_.beforeFromApp = true;
            U32 v = toU32(st.text());
            size_t cursor = std::min<size_t>(st.cursor(), v.size());
            size_t anchor = std::min<size_t>(st.anchor(), v.size());
            context_.before = toUTF8(v, cursor > kMaxBefore ? cursor - kMaxBefore : 0, cursor);
            if (anchor != cursor && context_.composing.empty()) {
                size_t lo = std::min(anchor, cursor), hi = std::max(anchor, cursor);
                context_.selection = toUTF8(v, lo, hi);
                context_.selectionOffset = static_cast<int>(lo) - static_cast<int>(cursor);
                context_.selectionSize = static_cast<unsigned>(hi - lo);
                // With a selection, "before" is what comes before it.
                context_.before = toUTF8(v, lo > kMaxBefore ? lo - kMaxBefore : 0, lo);
            }
            return;
        }
        size_t n = typed_.size();
        context_.before = toUTF8(typed_, n > kMaxBefore ? n - kMaxBefore : 0, n);
    }

    void trackTyped(fcitx::KeyEvent &keyEvent) {
        if (keyEvent.isRelease()) {
            return;
        }
        windows_->dispatch(); // apply window changes as they come
        if (isSecret(keyEvent.inputContext())) {
            typed_.clear();
            return;
        }
        const auto &pressed = keyEvent.key();
        if (!pressed.isModifier()) {
            // Not for Alt or Control alone: they come just before a key
            // like Alt+/, and would make what you just copied look old.
            sawTyping(keyEvent.inputContext());
        }
        const auto &key = keyEvent.key();
        if (key.check(FcitxKey_BackSpace)) {
            if (!typed_.empty()) {
                typed_.pop_back();
            }
            return;
        }
        if (key.states().test(fcitx::KeyState::Ctrl) || key.states().test(fcitx::KeyState::Alt) ||
            key.states().test(fcitx::KeyState::Super)) {
            typed_.clear();
            return;
        }
        if (key.check(FcitxKey_Return) || key.check(FcitxKey_KP_Enter)) {
            typed_.push_back('\n');
            return;
        }
        uint32_t c = fcitx::Key::keySymToUnicode(key.sym());
        if (c >= 0x20 && c != 0x7f) {
            typed_.push_back(c);
        } else if (!key.isModifier()) {
            typed_.clear(); // arrows, Home, Esc: the cursor may have moved
        }
        if (typed_.size() > 2 * kMaxBefore) {
            typed_.erase(typed_.begin(), typed_.begin() + kMaxBefore);
        }
    }

    // ---- opening and drawing ----

    void open(fcitx::InputContext *ic, const std::string &plugin) {
        readContext(ic);
        auto &panel = ic->inputPanel();
        savedList_ = panel.candidateList();
        savedAuxUp_ = panel.auxUp();
        savedPreedit_ = panel.preedit();
        panel.setPreedit(fcitx::Text());
        shown_ = true;
        openedBy_ = plugin;
        session_.clear();
        highlightId_.clear();
        clearInput();
        Row waiting;
        waiting.kind = "status";
        waiting.drawLabel = "\u3000 ";
        waiting.text = fcitx::Text("…", fcitx::TextFormatFlag::Italic);
        ic->updatePreedit();
        setRows(ic, {waiting}, fcitx::Text(), fcitx::Text());

        json_object *req = json_object_new_object();
        put(req, "before", context_.before);
        put(req, "selection", context_.selection);
        put(req, "composing", context_.composing);
        if (context_.selection.empty() && context_.composing.empty()) {
            put(req, "primary", context_.primary);
            put(req, "clipboard", context_.clipboard);
        }
        put(req, "app", ic->program());
        // Raw facts only; the daemon decides what they mean.
        WindowFacts win = windows_->active();
        json_object *window = json_object_new_object();
        put(window, "backend", win.backend);
        put(window, "title", win.title);
        put(window, "app_id", win.appId);
        json_object_object_add(window, "pid", json_object_new_int(win.pid));
        put(window, "program", win.program);
        put(window, "command", win.command);
        put(window, "cwd", win.cwd);
        json_object_object_add(req, "window", window);
        json_object *params = json_object_new_object();
        json_object_object_add(params, "request", req);
        put(params, "plugin", plugin);
        request(ic, "open", params);
    }

    void setRows(fcitx::InputContext *ic, std::vector<Row> rows, fcitx::Text header, fcitx::Text footer) {
        rows_ = std::move(rows);
        header_ = std::move(header);
        footer_ = std::move(footer);
        showPage(ic);
    }

    // Draws the page of the highlighted row (or of the first row you can
    // pick), plus the rows that are on every page.
    void showPage(fcitx::InputContext *ic) {
        int target = -1;
        for (size_t i = 0; i < rows_.size() && target < 0; i++) {
            if (rows_[i].pickable && rows_[i].page >= 0 && !highlightId_.empty() && rows_[i].id == highlightId_) {
                target = static_cast<int>(i);
            }
        }
        for (size_t i = 0; i < rows_.size() && target < 0; i++) {
            if (rows_[i].pickable && rows_[i].page >= 0) {
                target = static_cast<int>(i);
            }
        }
        const int page = target >= 0 ? rows_[target].page : 0;
        shownRows_.clear();
        for (size_t i = 0; i < rows_.size(); i++) {
            if (rows_[i].page == page || rows_[i].page < 0) {
                shownRows_.push_back(static_cast<int>(i));
            }
        }
        auto list = std::make_unique<fcitx::CommonCandidateList>();
        list->setLayoutHint(fcitx::CandidateLayoutHint::Vertical);
        list->setPageSize(std::max<int>(1, shownRows_.size()));
        // Selection keys only matter for drawing; onKey() handles labels.
        // By default (inheritLabels), keep the active IM's candidate labels
        // when it had a list open; fall back to Altype's own drawLabel.
        std::string keys;
        std::vector<std::string> labels;
        int imSlot = 0;
        for (size_t s = 0; s < shownRows_.size(); s++) {
            const size_t i = shownRows_[s];
            keys += (s ? " " : "") + std::string("F") + std::to_string(s + 1);
            std::string lbl = rows_[i].drawLabel;
            if (bindings_.inheritLabels && savedList_ && rows_[i].pickable && rows_[i].kind != "keep" &&
                !rows_[i].label.empty()) {
                if (imSlot < savedList_->size()) {
                    std::string imLbl = savedList_->label(imSlot).toString();
                    if (!imLbl.empty()) {
                        lbl = imLbl;
                    }
                }
                imSlot++;
            }
            labels.push_back(lbl);
        }
        list->setSelectionKey(fcitx::Key::keyListFromString(keys));
        list->setLabels(labels);
        auto ref = ic->watch();
        int cursor = -1;
        for (size_t s = 0; s < shownRows_.size(); s++) {
            const int idx = shownRows_[s];
            list->append<RowWord>(rows_[idx].text, rows_[idx].comment, [this, ref, idx]() {
                if (auto *target = ref.get()) {
                    pick(target, idx);
                }
            });
            if (idx == target) {
                cursor = static_cast<int>(s);
            }
        }
        if (cursor >= 0) {
            list->setGlobalCursorIndex(cursor);
            highlightId_ = rows_[target].id;
        } else {
            list->setGlobalCursorIndex(-1);
        }
        auto &panel = ic->inputPanel();
        panel.setCandidateList(std::move(list));
        panel.setAuxUp(header_);
        panel.setAuxDown(footer_);
        ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
    }

    void showView(fcitx::InputContext *ic, json_object *view) {
        if (boolean(view, "closed")) {
            hide(ic, "");
            return;
        }
        session_ = str(view, "session");
        revision_ = integer(view, "revision");
        std::vector<Row> rows;
        json_object *arr = get(view, "rows");
        for (size_t i = 0; arr && i < json_object_array_length(arr); i++) {
            json_object *r = json_object_array_get_idx(arr, i);
            Row row;
            row.id = str(r, "id");
            row.label = str(r, "label");
            row.kind = str(r, "kind");
            row.pickable = boolean(r, "pickable");
            row.page = integer(r, "page");
            json_object *look = get(r, "look");
            row.drawLabel = str(look, "label");
            row.text = styledLines(get(look, "lines"));
            appendLine(row.comment, get(look, "comment"));
            rows.push_back(std::move(row));
        }
        json_object *input = get(view, "input");
        if (input && json_object_is_type(input, json_type_object)) {
            std::string prompt = str(input, "prompt");
            bool live = boolean(input, "live");
            if (!inputActive_ || prompt != inputPrompt_ || live != inputLive_) {
                inputPrompt_ = std::move(prompt);
                inputLive_ = live;
                inputBuf_.clear();
                inputCursor_ = 0;
            }
            inputActive_ = true;
        } else {
            clearInput();
        }
        json_object *look = get(view, "look");
        fcitx::Text header = styledLines(get(look, "header"));
        if (inputActive_) {
            if (!header.empty()) {
                header.append("\n");
            }
            header.append(inputPrompt_, fcitx::TextFormatFlag::Bold);
            ic->inputPanel().setPreedit(inputPreedit());
        } else {
            ic->inputPanel().setPreedit(fcitx::Text());
        }
        fcitx::Text keys;
        appendLine(keys, get(look, "keys"));
        std::string hints = str(look, "hints");
        fcitx::Text auxDown;
        if (hints == "top") {
            auxDown = std::move(keys);
        } else if (hints != "off" && !keys.empty()) {
            Row footer;
            footer.id = "__keys__";
            footer.kind = "status";
            footer.pickable = false;
            footer.page = -1; // the key hints show on every page
            footer.drawLabel = "   ";
            footer.text = std::move(keys);
            rows.push_back(std::move(footer));
        }
        setRows(ic, std::move(rows), std::move(header), std::move(auxDown));
        if (boolean(view, "pending")) {
            json_object *params = sessionParams();
            json_object_object_add(params, "revision", json_object_new_int(revision_));
            request(ic, "wait", params);
        }
    }

    void showError(fcitx::InputContext *ic, const std::string &message) {
        FCITX_INFO() << "altype: " << message;
        if (!shown_) {
            return;
        }
        Row row;
        row.kind = "status";
        row.drawLabel = "\u3000 ";
        row.text = fcitx::Text(message, fcitx::TextFormatFlag::Italic);
        setRows(ic, {row}, fcitx::Text(), fcitx::Text());
    }

    // Closes the list. `how` tells the daemon why ("" when it already knows).
    void hide(fcitx::InputContext *ic, const std::string &how) {
        if (!how.empty() && !session_.empty()) {
            json_object *params = sessionParams();
            put(params, "how", how);
            if (int fd = sendLine(requestLine("close", params)); fd >= 0) {
                close(fd); // no reply needed
            }
        }
        shown_ = false;
        session_.clear();
        clearInput();
        cancelReply();
        rows_.clear();
        auto &panel = ic->inputPanel();
        panel.setAuxDown(fcitx::Text());
        panel.setAuxUp(savedAuxUp_);
        panel.setPreedit(savedPreedit_);
        if (savedList_) {
            panel.setCandidateList(std::make_unique<ForwardingList>(std::move(savedList_)));
        } else {
            panel.setCandidateList(nullptr);
        }
        savedList_.reset();
        ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
        loadBindings(true); // pick up key changes in config.yaml
    }

    // ---- picking ----

    void pick(fcitx::InputContext *ic, int idx) {
        if (idx >= 0 && idx < static_cast<int>(rows_.size()) && rows_[idx].pickable) {
            pickId(ic, rows_[idx].id);
        }
    }

    void pickId(fcitx::InputContext *ic, const std::string &id) {
        json_object *params = sessionParams();
        put(params, "row", id);
        request(ic, "pick", params);
    }

    void applyEdit(fcitx::InputContext *ic, json_object *edit) {
        flushPendingEdit(); // an edit still waiting goes first
        const std::string mode = str(edit, "mode");
        const int chars = integer(edit, "delete");
        const std::string text = str(edit, "text");
        shown_ = false;
        session_.clear();
        clearInput();
        savedList_.reset();
        rows_.clear();
        ic->inputPanel().reset();
        const bool pacedBackSpace = !context_.beforeFromApp && chars > 0 && mode != "selection";
        if (mode == "composing") {
            ic->reset(); // the input method drops the text you were composing
            if (!pacedBackSpace) {
                deleteBefore(ic, chars);
            }
        } else if (mode == "selection") {
            ic->deleteSurroundingText(context_.selectionOffset, context_.selectionSize);
        } else if (!pacedBackSpace) {
            deleteBefore(ic, chars);
        }
        if (pacedBackSpace) {
            // On Wayland terminals without surrounding-text support, forwardKey(BackSpace)
            // travels over virtual_keyboard while commitString travels over input_method_v2.
            // Pacing the BackSpaces avoids coalescing before committing.
            pendingDeletes_ = chars;
            pendingCommitText_ = text;
            // Our copy of the typed text loses these characters now, as in
            // deleteBefore(); the commit watcher adds `text` when it is typed.
            typed_.resize(typed_.size() - std::min<size_t>(chars, typed_.size()));
            schedulePacedEdit(ic->watch(), 2000);
        } else if (!text.empty()) {
            ic->commitString(text);
        }
        ic->updatePreedit();
        ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
        loadBindings(true);
    }

    void schedulePacedEdit(fcitx::TrackableObjectReference<fcitx::InputContext> ref, uint64_t delayUs) {
        pendingIc_ = std::move(ref);
        // accuracy=1 disables sd-event's default 250ms timer slack (0 means default slack).
        pendingCommit_ = instance_->eventLoop().addTimeEvent(
            CLOCK_MONOTONIC, fcitx::now(CLOCK_MONOTONIC) + delayUs, 1,
            [this](fcitx::EventSourceTime *source, uint64_t) {
                auto *target = pendingIc_.get();
                if (!target) {
                    pendingDeletes_ = 0;
                    pendingCommitText_.clear();
                    source->setEnabled(false);
                    return true;
                }
                const fcitx::Key bs(FcitxKey_BackSpace, fcitx::KeyStates(), 22);
                const int ts = static_cast<int>((fcitx::now(CLOCK_MONOTONIC) / 1000) & 0x3FFFFFFF);
                if (pendingDeletes_ > 0) {
                    target->forwardKey(bs, false, ts);
                    pendingDeletes_--;
                    source->setNextInterval(pendingDeletes_ > 0 ? 2000 : 25000);
                    source->setOneShot();
                } else {
                    source->setEnabled(false);
                    if (!pendingCommitText_.empty()) {
                        std::string text = std::move(pendingCommitText_);
                        pendingCommitText_.clear();
                        target->commitString(text);
                        target->updatePreedit();
                        target->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
                    }
                }
                return true;
            });
    }

    // Finishes a paced edit at once: before a new key, edit, or focus change,
    // so nothing lands between its BackSpaces and its text, and no text is lost.
    void flushPendingEdit() {
        if (pendingDeletes_ == 0 && pendingCommitText_.empty()) {
            return;
        }
        if (pendingCommit_) {
            pendingCommit_->setEnabled(false);
        }
        if (auto *target = pendingIc_.get()) {
            // A forwarded press is enough: the Wayland frontend adds the release.
            const fcitx::Key bs(FcitxKey_BackSpace, fcitx::KeyStates(), 22);
            int ts = static_cast<int>((fcitx::now(CLOCK_MONOTONIC) / 1000) & 0x3FFFFFFF);
            for (; pendingDeletes_ > 0; pendingDeletes_--) {
                target->forwardKey(bs, false, ts++);
            }
            if (!pendingCommitText_.empty()) {
                target->commitString(pendingCommitText_);
            }
        }
        pendingDeletes_ = 0;
        pendingCommitText_.clear();
    }

    // Deletes `chars` committed characters before the cursor.
    void deleteBefore(fcitx::InputContext *ic, int chars) {
        if (chars <= 0) {
            return;
        }
        if (context_.beforeFromApp) {
            ic->deleteSurroundingText(-chars, chars);
            return;
        }
        const fcitx::Key bs(FcitxKey_BackSpace, fcitx::KeyStates(), 22);
        const int base = static_cast<int>((fcitx::now(CLOCK_MONOTONIC) / 1000) & 0x3FFFFFFF);
        for (int i = 0; i < chars; i++) {
            ic->forwardKey(bs, false, base + i * 2);
            ic->forwardKey(bs, true, base + i * 2 + 1);
        }
        typed_.resize(typed_.size() - std::min<size_t>(chars, typed_.size()));
    }

    // ---- talking to the daemon ----

    json_object *sessionParams() const {
        json_object *params = json_object_new_object();
        put(params, "session", session_);
        return params;
    }

    // Sends one request without blocking; takes `params`. The reply arrives
    // in onReply(). A newer request replaces an older one (a "wait" that is
    // still open ends when you press →, for example).
    void request(fcitx::InputContext *ic, const std::string &method, json_object *params) {
        cancelReply();
        int fd = sendLine(requestLine(method, params));
        if (fd < 0) {
            showError(ic, "altype is not running: start it with systemctl --user start altype");
            return;
        }
        replyFd_ = fd;
        replyBuf_.clear();
        auto ref = ic->watch();
        replyIO_ = instance_->eventLoop().addIOEvent(
            fd, fcitx::IOEventFlag::In,
            [this, ref, method](fcitx::EventSourceIO *source, int fd, fcitx::IOEventFlags) {
                char buf[16384];
                ssize_t n = read(fd, buf, sizeof(buf));
                if (n > 0) {
                    replyBuf_.append(buf, n);
                    if (replyBuf_.find('\n') == std::string::npos) {
                        return true; // more to come
                    }
                }
                source->setEnabled(false); // the next request or hide() frees it
                std::string reply = replyBuf_;
                if (auto *ic = ref.get()) {
                    onReply(ic, method, reply);
                }
                return true;
            });
    }

    void cancelReply() {
        // This can run inside the reply callback itself (a "wait" after a
        // view), so keep the old event alive until the following cancel.
        if (replyIO_) {
            replyIO_->setEnabled(false);
        }
        oldReplyIO_ = std::move(replyIO_);
        if (replyFd_ >= 0) {
            close(replyFd_);
            replyFd_ = -1;
        }
    }

    void onReply(fcitx::InputContext *ic, const std::string &method, const std::string &line) {
        if (!shown_) {
            return;
        }
        json_object *root = line.empty() ? nullptr : json_tokener_parse(line.c_str());
        if (!root) {
            showError(ic, line.empty() ? "altype stopped before it answered. Press the key again." : "Bad reply from altype");
            return;
        }
        if (!boolean(root, "ok")) {
            std::string error = str(root, "error");
            json_object_put(root);
            showError(ic, error.empty() ? "altype could not answer" : error);
            return;
        }
        json_object *result = get(root, "result");
        if (method == "pick") {
            if (json_object *edit = get(result, "edit")) {
                applyEdit(ic, edit);
            } else if (json_object *view = get(result, "view")) {
                showView(ic, view);
            } else {
                hide(ic, ""); // closed: you kept your text
            }
        } else {
            showView(ic, result);
        }
        json_object_put(root);
    }

    fcitx::Instance *instance_;
    std::vector<std::unique_ptr<fcitx::HandlerTableEntry<fcitx::EventHandler>>> handlers_;
    std::unique_ptr<WindowInfo> windows_;
    fcitx::AddonInstance *clipboard_ = nullptr;
    std::string seenPrimary_;   // the primary selection when you last typed
    std::string seenClipboard_; // the clipboard when you last typed

    Bindings bindings_;
    bool loaded_ = false;
    Clock::time_point lastTry_{};

    bool shown_ = false;
    std::string openedBy_;
    std::string session_;
    int revision_ = 0;
    std::string highlightId_;
    std::vector<Row> rows_;
    std::vector<int> shownRows_; // the rows_ on the page shown, in list order
    fcitx::Text header_;
    fcitx::Text footer_;
    std::shared_ptr<fcitx::CandidateList> savedList_;
    fcitx::Text savedAuxUp_;
    fcitx::Text savedPreedit_;
    bool inputActive_ = false;
    bool inputLive_ = false;
    std::string inputPrompt_;
    U32 inputBuf_;
    size_t inputCursor_ = 0;
    Context context_;
    U32 typed_;

    std::unique_ptr<fcitx::EventSourceIO> replyIO_;
    std::unique_ptr<fcitx::EventSourceIO> oldReplyIO_;
    std::unique_ptr<fcitx::EventSourceTime> pendingCommit_;
    fcitx::TrackableObjectReference<fcitx::InputContext> pendingIc_;
    int pendingDeletes_ = 0;
    std::string pendingCommitText_;
    int replyFd_ = -1;
    std::string replyBuf_;
};

class AltypeFactory : public fcitx::AddonFactory {
    fcitx::AddonInstance *create(fcitx::AddonManager *manager) override { return new Altype(manager->instance()); }
};

} // namespace

FCITX_ADDON_FACTORY(AltypeFactory)
