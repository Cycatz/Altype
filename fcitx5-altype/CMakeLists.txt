cmake_minimum_required(VERSION 3.16)
project(fcitx5-altype C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(Fcitx5Core REQUIRED)
# Older fcitx5 (5.1.7 on Ubuntu 24.04) lacks some candidate list calls; the
# module skips them there. 5.1.12 becomes 50112.
string(REPLACE "." ";" FCITX5_VERSION_PARTS "${Fcitx5Core_VERSION}")
list(GET FCITX5_VERSION_PARTS 0 FCITX5_MAJOR)
list(GET FCITX5_VERSION_PARTS 1 FCITX5_MINOR)
list(GET FCITX5_VERSION_PARTS 2 FCITX5_PATCH)
math(EXPR ALTYPE_FCITX5_VERSION "${FCITX5_MAJOR} * 10000 + ${FCITX5_MINOR} * 100 + ${FCITX5_PATCH}")
find_package(Fcitx5Module REQUIRED COMPONENTS Wayland Clipboard)
find_package(PkgConfig REQUIRED)
pkg_check_modules(JSONC REQUIRED IMPORTED_TARGET json-c)
pkg_check_modules(WAYLAND REQUIRED IMPORTED_TARGET wayland-client)

# The active window and the program in front come from libwininfo, the
# C API of the wininfo Rust crate. Linked statically, so fcitx needs no
# library search path; the system libraries it needs come from Libs.private.
pkg_check_modules(WININFO REQUIRED wininfo)
find_library(WININFO_STATIC NAMES libwininfo.a HINTS ${WININFO_LIBRARY_DIRS} REQUIRED)
set(WININFO_SYSTEM_LIBS ${WININFO_STATIC_LIBRARIES})
list(REMOVE_ITEM WININFO_SYSTEM_LIBS wininfo)

add_library(altype MODULE altype.cpp windowinfo.cpp)
set_target_properties(altype PROPERTIES PREFIX "")
target_include_directories(altype PRIVATE ${WININFO_INCLUDE_DIRS})
target_link_libraries(altype Fcitx5::Core Fcitx5::Module::Wayland Fcitx5::Module::Clipboard PkgConfig::JSONC
  ${WININFO_STATIC} ${WININFO_SYSTEM_LIBS} PkgConfig::WAYLAND)
# Keep libwininfo's symbols (and Rust's) inside this module.
target_link_options(altype PRIVATE -Wl,--exclude-libs,ALL)

# The addon file fcitx reads, pointing at this build.
set(ALTYPE_LIBRARY ${CMAKE_CURRENT_BINARY_DIR}/altype)
configure_file(altype.conf.in ${CMAKE_CURRENT_BINARY_DIR}/altype.conf @ONLY)
target_compile_definitions(altype PRIVATE ALTYPE_FCITX5_VERSION=${ALTYPE_FCITX5_VERSION})

# `cmake --install`, for distro packages: the module and an addon file that
# names it, in fcitx5's own folders. make install uses the build folder instead.
set(ALTYPE_LIBRARY altype)
configure_file(altype.conf.in ${CMAKE_CURRENT_BINARY_DIR}/system/altype.conf @ONLY)
install(TARGETS altype DESTINATION "${FCITX_INSTALL_ADDONDIR}")
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/system/altype.conf DESTINATION "${FCITX_INSTALL_PKGDATADIR}/addon")
