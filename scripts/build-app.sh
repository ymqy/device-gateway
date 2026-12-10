#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="DeviceGateway"
BUNDLE_ID="io.local.devicegateway"
BUNDLE_OUT="${ROOT}/dist/${APP_NAME}.app"
DMG_OUT=""
ZIP_OUT=""
INSTALL_APP=1
BUILD_DMG=1
WRITE_DEV_HINT=1
BUILD_NUMBER="${BUILD_NUMBER:-1}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle-out)
      BUNDLE_OUT="$2"
      shift 2
      ;;
    --dmg-out)
      DMG_OUT="$2"
      BUILD_DMG=1
      shift 2
      ;;
    --zip-out)
      ZIP_OUT="$2"
      shift 2
      ;;
    --no-install)
      INSTALL_APP=0
      shift
      ;;
    --no-dmg)
      BUILD_DMG=0
      shift
      ;;
    --no-dev-hint)
      WRITE_DEV_HINT=0
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: scripts/build-app.sh [--bundle-out PATH] [--dmg-out PATH] [--zip-out PATH] [--no-install] [--no-dmg] [--no-dev-hint]
EOF
      exit 0
      ;;
    *)
      echo "unknown option: $1" >&2
      exit 2
      ;;
  esac
done

VERSION="$(/usr/bin/python3 -c '
import pathlib, re
text = pathlib.Path(r"'"${ROOT}"'/pyproject.toml").read_text("utf-8")
m = re.search(r"^version\s*=\s*\"([^\"]+)\"", text, re.M)
print(m.group(1) if m else "0.1.0")
')"

WORK_TMP="$(mktemp -d)"
trap 'rm -rf "$WORK_TMP"' EXIT

# 1. Generate AppIcon.icns
ICONSET="${WORK_TMP}/AppIcon.iconset"
swift "${ROOT}/macos/GenerateIcon.swift" "${ICONSET}"
ICNS="${WORK_TMP}/AppIcon.icns"
/usr/bin/iconutil -c icns "${ICONSET}" -o "${ICNS}"

# 2. Build clean bundle structure
STAGE_APP="${WORK_TMP}/${APP_NAME}.app"
CONTENTS="${STAGE_APP}/Contents"
MACOS_DIR="${CONTENTS}/MacOS"
RES_DIR="${CONTENTS}/Resources"
GW_DIR="${RES_DIR}/gateway"

mkdir -p "${MACOS_DIR}" "${GW_DIR}/src"

# 3. Compile Swift native Menu Bar controller
swiftc -O -parse-as-library -swift-version 5 -target arm64-apple-macosx14.0 \
  -framework Cocoa -framework ApplicationServices \
  "${ROOT}/macos/DeviceGatewayApp.swift" \
  -o "${MACOS_DIR}/${APP_NAME}"
chmod 0755 "${MACOS_DIR}/${APP_NAME}"

# 4. Copy pure gateway source (zero .venv / binaries)
cp "${ROOT}/pyproject.toml" "${GW_DIR}/pyproject.toml"
cp "${ROOT}/uv.lock" "${GW_DIR}/uv.lock"
cp "${ROOT}/README.md" "${GW_DIR}/README.md"
cp "${ICNS}" "${RES_DIR}/AppIcon.icns"
if [[ "${WRITE_DEV_HINT}" -eq 1 ]]; then
  printf '%s\n' "${ROOT}" > "${RES_DIR}/dev-repo-hint.txt"
fi

/usr/bin/python3 - "${ROOT}/src/device_gateway" "${GW_DIR}/src/device_gateway" <<'PY'
import pathlib, shutil, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
shutil.copytree(
    src,
    dst,
    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
)
PY

# Stamp built from source tree + lockfile so Bundled Mode skips redundant `uv sync`
/usr/bin/python3 - "${GW_DIR}" <<'PY'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
h = hashlib.sha256()
for p in sorted(root.rglob("*")):
    if p.is_file() and p.name != ".bundle-stamp":
        h.update(str(p.relative_to(root)).encode())
        h.update(b"\0")
        h.update(p.read_bytes())
(root / ".bundle-stamp").write_text(h.hexdigest() + "\n", encoding="utf-8")
PY

# 5. Info.plist
cat > "${CONTENTS}/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleExecutable</key>
  <string>${APP_NAME}</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${BUILD_NUMBER}</string>
  <key>LSMultipleInstancesProhibited</key>
  <true/>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSAppleEventsUsageDescription</key>
  <string>DeviceGateway executes owner-authorized AppleScript and app automation.</string>
  <key>NSDesktopFolderUsageDescription</key>
  <string>DeviceGateway accesses Desktop files when authorized by the owner.</string>
  <key>NSDocumentsFolderUsageDescription</key>
  <string>DeviceGateway accesses Documents files when authorized by the owner.</string>
  <key>NSDownloadsFolderUsageDescription</key>
  <string>DeviceGateway accesses Downloads files when authorized by the owner.</string>
</dict>
</plist>
EOF

# 6. Ad-hoc sign with fixed Bundle ID & verify
/usr/bin/codesign --force --sign - --identifier "${BUNDLE_ID}" "${STAGE_APP}"
/usr/bin/codesign --verify --deep --strict "${STAGE_APP}"

# 7. Place bundle output atomically
mkdir -p "$(dirname "${BUNDLE_OUT}")"
rm -rf "${BUNDLE_OUT}"
/usr/bin/ditto "${STAGE_APP}" "${BUNDLE_OUT}"
/usr/bin/codesign --verify --deep --strict "${BUNDLE_OUT}"
echo "app:  ${BUNDLE_OUT} ($(du -sh "${BUNDLE_OUT}" | awk '{print $1}'))"

LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"

if [[ "${INSTALL_APP}" -eq 1 ]]; then
  APP_DEST="${HOME}/Applications/${APP_NAME}.app"
  if [[ "${BUNDLE_OUT}" != "${APP_DEST}" ]]; then
    mkdir -p "${HOME}/Applications"
    rm -rf "${APP_DEST}"
    /usr/bin/ditto "${BUNDLE_OUT}" "${APP_DEST}"
    /usr/bin/codesign --verify --deep --strict "${APP_DEST}"
  fi
  if [[ -x "${LSREGISTER}" ]]; then
    "${LSREGISTER}" -f "${APP_DEST}" || true
  fi
  echo "inst: ${APP_DEST} ($(du -sh "${APP_DEST}" | awk '{print $1}'))"
fi

if [[ -n "${ZIP_OUT}" ]]; then
  mkdir -p "$(dirname "${ZIP_OUT}")"
  rm -f "${ZIP_OUT}"
  /usr/bin/ditto -c -k --sequesterRsrc --keepParent "${BUNDLE_OUT}" "${ZIP_OUT}"
  echo "zip:  ${ZIP_OUT} ($(ls -lh "${ZIP_OUT}" | awk '{print $5}'))"
fi

if [[ "${BUILD_DMG}" -eq 1 ]]; then
  if [[ -z "${DMG_OUT}" ]]; then
    DMG_OUT="${HOME}/Downloads/${APP_NAME}-${VERSION}-arm64.dmg"
  fi
  mkdir -p "$(dirname "${DMG_OUT}")"
  DMG_STAGE="${WORK_TMP}/dmg-stage"
  mkdir -p "${DMG_STAGE}"
  /usr/bin/ditto "${BUNDLE_OUT}" "${DMG_STAGE}/${APP_NAME}.app"
  ln -s /Applications "${DMG_STAGE}/Applications"
  rm -f "${DMG_OUT}"
  HDIUTIL_OK=0
  for attempt in 1 2 3; do
    if /usr/bin/hdiutil create \
      -volname "${APP_NAME}" \
      -srcfolder "${DMG_STAGE}" \
      -ov \
      -format UDZO \
      "${DMG_OUT}" >/dev/null; then
      HDIUTIL_OK=1
      break
    fi
    echo "hdiutil create failed on attempt ${attempt}; retrying..." >&2
    rm -f "${DMG_OUT}"
    sleep 2
  done
  if [[ "${HDIUTIL_OK}" -ne 1 ]]; then
    echo "hdiutil create failed after 3 attempts" >&2
    exit 1
  fi
  echo "dmg:  ${DMG_OUT} ($(ls -lh "${DMG_OUT}" | awk '{print $5}'))"
fi
