# shellcheck shell=sh
# Sourced by install.sh, uninstall.sh and the launcher; defines how the app copy (CAO.app) is told apart, built and healed.
# install.sh copies this file into the window's home (app-copy/app-copy.sh, with app-copy/CAO.icns), so the launcher can
# rebuild the copy without this example's folder.
#
# The app copy is a renamed clone of the Herdr app. Two things mark it as ours: the plist key below, which holds the
# Herdr version the copy was made from and tells install.sh and the launcher whether to rebuild it, and a marker file in
# the bundle. install.sh refuses to replace, and uninstall.sh refuses to remove, a CAO.app folder with neither, with one
# exception, a copy the Herdr updater replaced (app_copy_replaced): Herdr's updater runs inside the copy and swaps the
# whole bundle for a stock Herdr release, which drops both marks. Such a bundle is never deleted, only moved aside.
COPY_MARK_KEY=CAOWindowSourceVersion
COPY_MARKER_FILE=Contents/Resources/cao-window-copy
COPY_BUNDLE_ID=dev.herdr.app.cao
HERDR_BUNDLE_ID=dev.herdr.app
# What Herdr's updater leaves next to the bundle it runs from (seen with Herdr 0.1.19 staging 0.1.20): the verified download
# and its manifest, which it swaps in when the app quits or installs at the next start, and the bundle it swapped out.
# With the first two moved away while the app runs, its quit swaps nothing.
COPY_STAGING_SUFFIXES=".new.noindex .new.json.noindex .old.noindex"

# PlistBuddy lives in /usr/libexec, which is not on PATH; a PlistBuddy on PATH wins (the tests put a stub there).
plistbuddy() {
    if command -v PlistBuddy >/dev/null 2>&1; then PlistBuddy "$@"; else /usr/libexec/PlistBuddy "$@"; fi
}
plist_has_tool() { command -v PlistBuddy >/dev/null 2>&1 || [ -x /usr/libexec/PlistBuddy ]; }

# plist_get FILE KEY: print the value of a top-level key; fails when the file or the key is missing.
plist_get() { plistbuddy -c "Print :$2" "$1" 2>/dev/null; }

# plist_put FILE KEY VALUE: set a top-level string key, adding it when the file has none. One command per call.
plist_put() {
    plistbuddy -c "Set :$2 $3" "$1" >/dev/null 2>&1 || plistbuddy -c "Add :$2 string $3" "$1" >/dev/null
}

# app_copy_mark DIR: prints the Herdr version recorded in DIR when DIR is a real folder (not a link) whose
# Contents/Info.plist carries our key; fails for anything else.
app_copy_mark() {
    [ -d "$1" ] && [ ! -L "$1" ] || return 1
    ac_v=$(plist_get "$1/Contents/Info.plist" "$COPY_MARK_KEY") || return 1
    [ -n "$ac_v" ] || return 1
    printf '%s\n' "$ac_v"
}

# app_copy_is_ours DIR: true for a real folder (not a link) that is a copy install.sh made: its Info.plist
# carries our key, or the bundle holds our marker file (a regular file).
app_copy_is_ours() {
    [ -d "$1" ] && [ ! -L "$1" ] || return 1
    app_copy_mark "$1" >/dev/null 2>&1 && return 0
    [ -f "$1/$COPY_MARKER_FILE" ] && [ ! -L "$1/$COPY_MARKER_FILE" ]
}

# app_copy_replaced DIR: true for a real folder (not a link) named CAO.app that carries none of our marks and whose
# Info.plist names Herdr's own bundle id: what Herdr's updater puts in place of the copy (it keeps the bundle's path).
# Callers ask it only of the path an install recorded as its copy (the manifest's appCopy.path, which is also the path
# baked into the launcher), and they never delete such a folder, they move it aside or leave it: a Herdr bundle somebody
# put there by hand is renamed, not lost.
app_copy_replaced() {
    case $1 in */CAO.app) ;; *) return 1 ;; esac
    [ -d "$1" ] && [ ! -L "$1" ] || return 1
    app_copy_is_ours "$1" && return 1
    [ "$(plist_get "$1/Contents/Info.plist" CFBundleIdentifier || true)" = "$HERDR_BUNDLE_ID" ]
}

# app_copy_staged COPY: true when any of the updater's files stands next to COPY.
app_copy_staged() {
    for ac_s in $COPY_STAGING_SUFFIXES; do
        if [ -e "$1$ac_s" ] || [ -L "$1$ac_s" ]; then return 0; fi
    done
    return 1
}

ac_say() { printf '%s: %s\n' "${AC_WHO:-install}" "$*"; }
ac_err() { printf '%s: %s\n' "${AC_WHO:-install}" "$*" >&2; }

# app_copy_set_aside COPY EPOCH WHOLE: moves the updater's files next to COPY, and COPY itself when WHOLE is 1, into one
# new folder <COPY>.replaced-<EPOCH>.noindex (or <...>-<n>.noindex when that name is taken), keeping their names. Nothing is
# deleted: the folder can be removed by hand. ".noindex" keeps Spotlight from listing the Herdr bundles inside it. Sets
# AC_ASIDE to the folder, or to nothing when there was nothing to move.
app_copy_set_aside() {
    AC_ASIDE=
    [ "$3" = 1 ] || app_copy_staged "$1" || return 0
    ac_aside=$1.replaced-$2.noindex
    ac_n=0
    while [ -e "$ac_aside" ] || [ -L "$ac_aside" ]; do ac_n=$((ac_n + 1)); ac_aside=$1.replaced-$2-$ac_n.noindex; done
    mkdir -- "$ac_aside" || { ac_err "cannot create $ac_aside"; return 1; }
    for ac_s in $COPY_STAGING_SUFFIXES; do
        if [ -e "$1$ac_s" ] || [ -L "$1$ac_s" ]; then
            mv -- "$1$ac_s" "$ac_aside/" || { ac_err "cannot move $1$ac_s to $ac_aside"; return 1; }
        fi
    done
    if [ "$3" = 1 ]; then
        mv -- "$1" "$ac_aside/" || { ac_err "cannot move $1 to $ac_aside"; return 1; }
    fi
    AC_ASIDE=$ac_aside
}

# The folder a copy is built in. Only a folder of exactly this name, which this shell made, is ever removed.
APP_NEW=
app_copy_drop_new() {
    case $APP_NEW in /*/.CAO-new.*.app) [ ! -e "$APP_NEW" ] || rm -r -- "$APP_NEW" ;; esac
    APP_NEW=
}
ac_fail() { ac_err "$*"; app_copy_drop_new; return 1; }

# app_copy_build APP COPY ICON VERSION: builds a new copy of APP next to COPY (same folder, so the clone is cheap and the
# final move is a rename), as APP_NEW: the name CAO, our bundle id and icon, VERSION as our key and in the marker file,
# no extended attributes, signed ad hoc and verified. On failure it says why, removes what it built and returns 1;
# COPY itself is not touched.
app_copy_build() {
    ab_dir=${2%/*}; [ -n "$ab_dir" ] || ab_dir=/
    mkdir -p -- "$ab_dir" || { ac_err "cannot create $ab_dir"; return 1; }
    APP_NEW=$ab_dir/.CAO-new.$$.app
    # cp -c clones on APFS (59 MB shared with the Herdr app, not duplicated). A volume that cannot clone gets a plain copy.
    if ! cp -cR "$1" "$APP_NEW" 2>/dev/null; then
        app_copy_drop_new; APP_NEW=$ab_dir/.CAO-new.$$.app
        cp -R "$1" "$APP_NEW" || { ac_fail "cannot copy $1 to $APP_NEW"; return 1; }
    fi
    ab_plist=$APP_NEW/Contents/Info.plist
    plist_put "$ab_plist" CFBundleName CAO && plist_put "$ab_plist" CFBundleDisplayName CAO \
        && plist_put "$ab_plist" CFBundleIdentifier "$COPY_BUNDLE_ID" && plist_put "$ab_plist" CFBundleIconFile CAO.icns \
        && plist_put "$ab_plist" "$COPY_MARK_KEY" "$4" || { ac_fail "cannot edit $ab_plist"; return 1; }
    # An icon named through an asset catalog would win over the file; Herdr 0.1.18 to 0.1.20 have none, a later one might.
    plistbuddy -c "Delete :CFBundleIconName" "$ab_plist" >/dev/null 2>&1 || true
    mkdir -p -- "$APP_NEW/Contents/Resources" && cp -- "$3" "$APP_NEW/Contents/Resources/CAO.icns" \
        || { ac_fail "cannot put the icon in $APP_NEW"; return 1; }
    # The marker is written before the bundle is signed, so the signature covers it.
    printf '%s\n' "$4" > "$APP_NEW/$COPY_MARKER_FILE" || { ac_fail "cannot mark $APP_NEW as ours"; return 1; }
    # The changed plist breaks the original signature; an ad-hoc one makes the bundle valid again (it has no Team ID, so
    # Herdr's own entitlements and updater trust do not carry over; see the README).
    xattr -cr "$APP_NEW" || { ac_fail "xattr -cr failed on $APP_NEW"; return 1; }
    codesign --force --deep -s - "$APP_NEW" || { ac_fail "codesign could not sign $APP_NEW"; return 1; }
    codesign -v "$APP_NEW" || { ac_fail "codesign could not verify $APP_NEW"; return 1; }
}

# app_copy_place COPY EPOCH: puts APP_NEW (built by app_copy_build) at COPY. A copy of ours there is removed (it holds
# nothing but what the build makes); a copy the updater replaced is moved aside with the updater's files; anything else
# stops the move and is left in place.
app_copy_place() {
    if [ -e "$1" ] || [ -L "$1" ]; then
        if app_copy_is_ours "$1"; then
            app_copy_set_aside "$1" "$2" 0 || { app_copy_drop_new; return 1; }
            rm -r -- "$1" || { ac_fail "cannot remove the old $1"; return 1; }
        elif app_copy_replaced "$1"; then
            app_copy_set_aside "$1" "$2" 1 || { app_copy_drop_new; return 1; }
        else
            ac_fail "$1 is no longer a copy this installer made; it was left in place"; return 1
        fi
    else
        app_copy_set_aside "$1" "$2" 0 || { app_copy_drop_new; return 1; }
    fi
    mv -- "$APP_NEW" "$1" || { ac_fail "cannot move the new copy to $1"; return 1; }
    APP_NEW=
}

# app_copy_running COPY: true while a process runs a program from inside COPY (macOS ps prints each program's path).
app_copy_running() {
    ps -axo comm= 2>/dev/null | grep -Fq -- "$1/Contents/"
}

# app_copy_heal COPY APP ICON: the launcher's check, made before it opens COPY. True when COPY is ready to open; false
# (with the reason on stderr) when the launcher should open APP instead.
#   - no folder at COPY: false, quietly (a copy you removed stays removed; run the installer to make one);
#   - a window runs from COPY: true, and nothing is touched (the launcher only brings that window back);
#   - ours, made from the version APP has now, no updater files next to it: true, nothing is touched;
#   - ours with updater files next to it: they are moved aside, so the next start does not install the staged update;
#   - ours but made from another version, or with the plist key gone: rebuilt from APP;
#   - replaced by the updater (app_copy_replaced): moved aside with the updater's files, and rebuilt from APP;
#   - anything else: false, untouched.
app_copy_heal() {
    ah_copy=$1 ah_app=$2 ah_icon=$3
    [ -d "$ah_copy" ] && [ ! -L "$ah_copy" ] || return 1
    if app_copy_running "$ah_copy"; then return 0; fi
    ah_ver=$(plist_get "$ah_app/Contents/Info.plist" CFBundleShortVersionString || true)
    ah_epoch=$(date +%s)
    if app_copy_is_ours "$ah_copy"; then
        ah_mark=$(app_copy_mark "$ah_copy" 2>/dev/null || true)
        if [ -z "$ah_ver" ] || [ "$ah_mark" = "$ah_ver" ]; then
            [ -n "$ah_ver" ] || ac_err "cannot read the version of $ah_app, so $ah_copy is opened as it is"
            app_copy_staged "$ah_copy" || return 0
            app_copy_set_aside "$ah_copy" "$ah_epoch" 0 || return 0
            ac_err "moved the files of a Herdr update that $ah_copy had staged to $AC_ASIDE, so the update does not replace the copy"
            return 0
        fi
        ah_why="$ah_copy was made from Herdr ${ah_mark:-(no version recorded)} and $ah_app is $ah_ver" ah_moved="the updater's files"
    elif app_copy_replaced "$ah_copy"; then
        if [ -z "$ah_ver" ]; then ac_err "$ah_copy was replaced by a Herdr update, and the version of $ah_app cannot be read; opening $ah_app instead"; return 1; fi
        ah_why="a Herdr update replaced $ah_copy with Herdr $(plist_get "$ah_copy/Contents/Info.plist" CFBundleShortVersionString || echo '(unknown version)')"
        ah_moved="that bundle and the updater's files"
    else
        ac_err "$ah_copy is not a copy the CAO window installer made; opening $ah_app instead"
        return 1
    fi
    [ -f "$ah_icon" ] || { ac_err "$ah_why, and the icon $ah_icon is missing (run the installer again); opening $ah_app instead"; return 1; }
    # Signing takes seconds: an interrupt (Ctrl-C, a closed terminal) removes the half-built copy and leaves COPY as it was.
    trap 'app_copy_drop_new; exit 130' INT
    trap 'app_copy_drop_new; exit 143' TERM
    trap 'app_copy_drop_new; exit 129' HUP
    if ! app_copy_build "$ah_app" "$ah_copy" "$ah_icon" "$ah_ver"; then
        trap - INT TERM HUP
        ac_err "$ah_why, and it could not be rebuilt; opening $ah_app instead"; return 1
    fi
    # Another launch may have opened a window from COPY while this one built: that window keeps its bundle.
    if app_copy_running "$ah_copy"; then
        app_copy_drop_new; trap - INT TERM HUP
        ac_err "$ah_why, but a window started from it meanwhile, so it was left as it is"
        return 0
    fi
    if ! app_copy_place "$ah_copy" "$ah_epoch"; then
        trap - INT TERM HUP
        ac_err "$ah_why, and the rebuilt copy could not be put in place; opening $ah_app instead"; return 1
    fi
    trap - INT TERM HUP
    ac_err "$ah_why: rebuilt it as CAO from $ah_app${AC_ASIDE:+, and moved $ah_moved to $AC_ASIDE}"
    return 0
}
