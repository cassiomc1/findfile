#!/usr/bin/env bash
# ==============================================================================
# FindFile — package and install the macOS app.
# Creates FindFile.app and a terminal command.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="FindFile"
DEFAULT_TARGET="/Applications/${APP_NAME}.app"
USER_TARGET="$HOME/Applications/${APP_NAME}.app"
TARGET_APP="$DEFAULT_TARGET"
INSTALL_CLI=true

usage() {
    cat <<EOF
Usage: $0 [options]

Options:
  --system           Install to /Applications (default)
  --user             Install to ~/Applications
  --target PATH      Custom destination for the .app bundle
  --no-cli           Do not install the 'findfile' terminal command
  -h, --help         Show this help
EOF
    exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --system)
            TARGET_APP="$DEFAULT_TARGET"
            shift
            ;;
        --user)
            TARGET_APP="$USER_TARGET"
            shift
            ;;
        --target)
            [[ -n "${2:-}" ]] || { echo "Error: --target requires a path"; exit 1; }
            TARGET_APP="$2"
            shift 2
            ;;
        --no-cli)
            INSTALL_CLI=false
            shift
            ;;
        -h|--help)
            usage
            ;;
        *)
            echo "Unknown option: $1"
            usage 1
            ;;
    esac
done

echo "Packaging FindFile..."
echo "App destination: $TARGET_APP"

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "Error: build_app.sh packages a macOS application and requires macOS."
    exit 1
fi

if [[ ! -f "$SCRIPT_DIR/findfile.py" ]]; then
    echo "Error: findfile.py was not found next to build_app.sh."
    exit 1
fi

# Keep the bundle version in sync with the application.
APP_VERSION="$(sed -n 's/^__version__ = "\([^"]*\)"/\1/p' "$SCRIPT_DIR/findfile.py" | head -n 1)"
APP_VERSION="${APP_VERSION:-0.0.0}"
echo "Version: $APP_VERSION"

TARGET_PARENT="$(dirname "$TARGET_APP")"
if [[ ! -d "$TARGET_PARENT" ]]; then
    mkdir -p "$TARGET_PARENT" 2>/dev/null || true
fi
if [[ ! -w "$TARGET_PARENT" ]]; then
    echo "Error: cannot write to $TARGET_PARENT"
    echo "Try: $0 --user"
    exit 1
fi
TARGET_PARENT="$(cd "$TARGET_PARENT" && pwd)"
TARGET_APP="$TARGET_PARENT/$(basename "$TARGET_APP")"

validate_destination() {
    if [[ -L "$TARGET_APP" ]]; then
        echo "Error: $TARGET_APP is a symlink; refusing to replace it."
        exit 1
    fi
    if [[ -e "$TARGET_APP" ]]; then
        if [[ ! -d "$TARGET_APP" || "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$TARGET_APP/Contents/Info.plist" 2>/dev/null || true)" != "com.cassio.findfile" ]]; then
            echo "Error: $TARGET_APP exists and is not a FindFile bundle."
            exit 1
        fi
    fi
}
validate_destination

# 1. Make sure the icon exists
ICON_PATH="$SCRIPT_DIR/assets/AppIcon.icns"
if [[ ! -f "$ICON_PATH" ]]; then
    echo "Generating AppIcon.icns..."
    if ! python3 -c "import PIL" >/dev/null 2>&1; then
        echo "Error: Pillow is required to generate the icon."
        echo "Run: python3 -m pip install pillow"
        exit 1
    fi
    python3 "$SCRIPT_DIR/scripts/generate_icon.py" "$ICON_PATH"
fi

# 2. Build beside the destination so the completed bundle can be renamed into place.
STAGING_DIR="$(mktemp -d "$TARGET_PARENT/.FindFile-build.XXXXXX")"
STAGED_APP="$STAGING_DIR/$APP_NAME.app"
BACKUP_APP="$STAGING_DIR/previous.app"
SWAP_COMPLETE=false

cleanup() {
    local status=$?
    trap - EXIT HUP INT TERM
    if [[ "$SWAP_COMPLETE" != true && -e "$BACKUP_APP" ]]; then
        if [[ -e "$TARGET_APP" || -L "$TARGET_APP" ]] || ! mv "$BACKUP_APP" "$TARGET_APP"; then
            echo "Error: could not restore the previous bundle. Backup retained at: $BACKUP_APP" >&2
            rm -rf "$STAGED_APP" || true
            exit 1
        fi
    fi
    rm -rf "$STAGING_DIR" || true
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

CONTENTS_DIR="$STAGED_APP/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"

echo "Creating bundle directories..."
mkdir -p "$MACOS_DIR" "$RESOURCES_DIR"

# 3. Write Info.plist
echo "Writing Info.plist..."
cat << EOF > "$CONTENTS_DIR/Info.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>FindFile</string>
    <key>CFBundleDisplayName</key>
    <string>FindFile</string>
    <key>CFBundleIdentifier</key>
    <string>com.cassio.findfile</string>
    <key>CFBundleVersion</key>
    <string>${APP_VERSION}</string>
    <key>CFBundleShortVersionString</key>
    <string>${APP_VERSION}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleSignature</key>
    <string>????</string>
    <key>CFBundleExecutable</key>
    <string>FindFile</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>LSMinimumSystemVersion</key>
    <string>10.15</string>
    <key>LSApplicationCategoryType</key>
    <string>public.app-category.utilities</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$CONTENTS_DIR/Info.plist" >/dev/null
fi

# PkgInfo
echo -n "APPL????" > "$CONTENTS_DIR/PkgInfo"

# 4. Copy the icon and project files
echo "Copying resources..."
cp "$ICON_PATH" "$RESOURCES_DIR/AppIcon.icns"
cp "$SCRIPT_DIR/findfile.py" "$RESOURCES_DIR/findfile.py"
cp "$SCRIPT_DIR/requirements.txt" "$RESOURCES_DIR/requirements.txt"

# 5. Terminal launcher (Contents/Resources/findfile.command)
cat << 'EOF' > "$RESOURCES_DIR/findfile.command"
#!/usr/bin/env bash
# ⚡ FindFile Terminal Runner

printf "\033]0;%s\007" "⚡ FindFile"

# Start in the home folder when no arguments were passed.
if [ $# -eq 0 ]; then
    cd "$HOME" || exit 1
fi

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET_PY="$APP_DIR/findfile.py"
VENV_DIR="$HOME/Library/Application Support/FindFile/venv"

find_python() {
    local candidates=(
        "$VENV_DIR/bin/python3"
    )
    # Prefer the managed venv, then Python.framework (newest first), Homebrew, and PATH.
    while IFS= read -r p; do
        candidates+=("$p")
    done < <(ls -1r /Library/Frameworks/Python.framework/Versions/*/bin/python3 2>/dev/null || true)

    candidates+=(
        "$(command -v python3 2>/dev/null || true)"
        "/opt/homebrew/bin/python3"
        "/usr/local/bin/python3"
        "/usr/bin/python3"
    )

    for p in "${candidates[@]}"; do
        if [ -n "$p" ] && [ -x "$p" ]; then
            if "$p" -c "import textual, rich" >/dev/null 2>&1; then
                echo "$p"
                return 0
            fi
        fi
    done
    return 1
}

PY_EXEC="$(find_python || true)"

if [ -z "$PY_EXEC" ]; then
    echo "Python with 'textual' and 'rich' was not found."
    echo "Installing dependencies in $VENV_DIR..."
    BASE_PY="$(command -v python3 || true)"
    if [ -n "$BASE_PY" ]; then
        mkdir -p "$(dirname "$VENV_DIR")"
        "$BASE_PY" -m venv "$VENV_DIR"
        "$VENV_DIR/bin/pip" install --upgrade pip
        "$VENV_DIR/bin/pip" install -r "$APP_DIR/requirements.txt"
        PY_EXEC="$VENV_DIR/bin/python3"
    else
        echo "Install Python 3, then run: pip3 install textual rich"
        read -r -p "Press Enter to close..."
        exit 1
    fi
fi

"$PY_EXEC" "$TARGET_PY" "$@"
EXIT_CODE=$?

exit $EXIT_CODE
EOF
chmod +x "$RESOURCES_DIR/findfile.command"

# 6. Bundle executable (Contents/MacOS/FindFile)
cat << 'EOF' > "$MACOS_DIR/FindFile"
#!/usr/bin/env bash
# ⚡ FindFile macOS App Entrypoint

DIR="$(cd "$(dirname "$0")/.." && pwd)"
RESOURCES="$DIR/Resources"

# Open a Terminal window through Launch Services.
open -a Terminal "$RESOURCES/findfile.command"
EOF
chmod +x "$MACOS_DIR/FindFile"

# 7. Validate the completed bundle, then swap it into place with rollback protection.
if [[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$CONTENTS_DIR/Info.plist" 2>/dev/null || true)" != "com.cassio.findfile" ||
      ! -s "$RESOURCES_DIR/AppIcon.icns" || ! -s "$RESOURCES_DIR/findfile.py" ||
      ! -s "$RESOURCES_DIR/requirements.txt" || ! -x "$RESOURCES_DIR/findfile.command" ||
      ! -x "$MACOS_DIR/FindFile" ]]; then
    echo "Error: the staged FindFile bundle is incomplete or invalid."
    exit 1
fi
bash -n "$RESOURCES_DIR/findfile.command"
bash -n "$MACOS_DIR/FindFile"

# Recheck before replacing in case the destination changed while packaging.
validate_destination
if [[ -e "$TARGET_APP" ]]; then
    echo "Replacing the existing FindFile bundle..."
    mv "$TARGET_APP" "$BACKUP_APP"
fi
if ! mv "$STAGED_APP" "$TARGET_APP"; then
    echo "Error: could not install the staged FindFile bundle." >&2
    exit 1
fi
SWAP_COMPLETE=true

# Register only the successfully installed bundle with Launch Services.
touch "$TARGET_APP"
if [[ -x "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister" ]]; then
    /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$TARGET_APP" 2>/dev/null || true
fi

echo "App installed at: $TARGET_APP"

# 8. Install the findfile terminal command
if [[ "$INSTALL_CLI" == true ]]; then
    CLI_BIN_DIR="$HOME/.local/bin"
    mkdir -p "$CLI_BIN_DIR"
    CLI_PATH="$CLI_BIN_DIR/findfile"
    APP_PY_Q="$(printf '%q' "$TARGET_APP/Contents/Resources/findfile.py")"
    FALLBACK_PY_Q="$(printf '%q' "$SCRIPT_DIR/findfile.py")"

    cat << EOF > "$CLI_PATH"
#!/usr/bin/env bash
# ⚡ FindFile CLI Wrapper

APP_PY=${APP_PY_Q}
if [[ ! -f "\$APP_PY" ]]; then
    APP_PY=${FALLBACK_PY_Q}
fi

PY_EXEC=""
while IFS= read -r p; do
    if [[ -n "\$p" && -x "\$p" ]] && "\$p" -c "import textual, rich" >/dev/null 2>&1; then
        PY_EXEC="\$p"
        break
    fi
done < <(
    printf "%s\n" "\$HOME/Library/Application Support/FindFile/venv/bin/python3"
    ls -1r /Library/Frameworks/Python.framework/Versions/*/bin/python3 2>/dev/null || true
    command -v python3 2>/dev/null || true
    printf "%s\n" "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "/usr/bin/python3"
)

if [[ -z "\$PY_EXEC" ]]; then
    PY_EXEC="python3"
fi

exec "\$PY_EXEC" "\$APP_PY" "\$@"
EOF
    chmod +x "$CLI_PATH"
    echo "Terminal command installed at: $CLI_PATH"
fi

echo ""
echo "Done. FindFile $APP_VERSION is installed."
echo "   - App: Applications > FindFile, or Spotlight / Launchpad"
echo "   - Terminal: run 'findfile' from any folder"
echo ""
