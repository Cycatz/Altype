// What the user types into, for place rules (when:): the active
// window (title, app id, pid) and the program in front, such as nvim in a
// terminal. The lookup lives in libwininfo (github.com/Cycatz/wininfo); this only hands it
// the Wayland connections fcitx already has, because KWin lists windows
// only on connections that are allowed to see them, and fcitx's are.
#pragma once

#include <fcitx/addoninstance.h>
#include <memory>
#include <string>
#include <sys/types.h>

struct WindowFacts {
    std::string backend; // "kde", "wlr", "gnome", "x11", ..., or "" if unknown
    std::string title;
    std::string appId;
    pid_t pid = 0;
    // The program in front: in a terminal, the one running in it.
    std::string program;
    std::string command;
    std::string cwd;
};

class WindowInfo {
public:
    // `wayland` is fcitx's wayland module, or null when it is not loaded.
    explicit WindowInfo(fcitx::AddonInstance *wayland);
    ~WindowInfo();

    WindowFacts active() const;
    // Applies window events that arrived meanwhile. Cheap; never blocks.
    void dispatch() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};
