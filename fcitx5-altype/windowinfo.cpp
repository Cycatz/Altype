#include "windowinfo.h"

#include <fcitx-utils/handlertable.h>
#include <wayland_public.h>
#include <wininfo.h>

struct WindowInfo::Impl {
    wininfo *wi = wininfo_new_empty();
    std::unique_ptr<fcitx::HandlerTableEntry<fcitx::WaylandConnectionCreated>>
        created;
    std::unique_ptr<fcitx::HandlerTableEntry<fcitx::WaylandConnectionClosed>>
        closed;

    ~Impl() {
        created.reset();
        closed.reset();
        wininfo_free(wi);
    }
};

WindowInfo::WindowInfo(fcitx::AddonInstance *wayland)
    : impl_(std::make_unique<Impl>()) {
    if (!wayland || !impl_->wi) {
        return;
    }
    auto *wi = impl_->wi;
    // fcitx also calls this for connections that already exist.
    impl_->created =
        wayland->call<fcitx::IWaylandModule::addConnectionCreatedCallback>(
            [wi](const std::string &, wl_display *display,
                 fcitx::FocusGroup *) {
                wininfo_attach_wayland(wi, display);
            });
    impl_->closed =
        wayland->call<fcitx::IWaylandModule::addConnectionClosedCallback>(
            [wi](const std::string &, wl_display *display) {
                wininfo_detach_wayland(wi, display);
            });
}

WindowInfo::~WindowInfo() = default;

void WindowInfo::dispatch() const {
    if (impl_->wi) {
        wininfo_dispatch(impl_->wi);
    }
}

WindowFacts WindowInfo::active() const {
    WindowFacts facts;
    if (!impl_->wi) {
        return facts;
    }
    wininfo_window win;
    if (wininfo_active(impl_->wi, &win) != 0) {
        return facts;
    }
    facts.backend = win.backend;
    facts.title = win.title;
    facts.appId = win.app_id;
    facts.pid = win.pid;
    wininfo_window_clear(&win);
    wininfo_process fg;
    if (facts.pid > 0 && wininfo_foreground(facts.pid, &fg) == 0) {
        facts.program = fg.name;
        facts.command = fg.command;
        facts.cwd = fg.cwd;
        wininfo_process_clear(&fg);
    }
    return facts;
}
