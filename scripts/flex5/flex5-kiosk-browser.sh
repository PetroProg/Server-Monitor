#!/usr/bin/env bash
set -u

ENV_FILE=${HOME}/.config/kiosk.env
if [[ -r ${ENV_FILE} ]]; then
  # shellcheck disable=SC1090
  source ${ENV_FILE}
fi

URL=${DASHBOARD_URL:-https://your-server.ts.net:8445/kiosk}
if [[ ${URL} != */kiosk* ]]; then
  URL=${URL%/}/kiosk
fi
UID_NUM=$(id -u)

LOCK_FILE=/run/user/${UID_NUM}/flex5-kiosk-browser.lock
exec 9>${LOCK_FILE}
if ! flock -n 9; then
  exit 0
fi

while [[ -n ${WAYLAND_DISPLAY:-} && -S /run/user/${UID_NUM}/${WAYLAND_DISPLAY} ]]; do
  google-chrome-stable \
    --kiosk \
    --app=${URL} \
    --ozone-platform=wayland \
    --noerrdialogs \
    --disable-infobars \
    --no-first-run \
    --disable-session-crashed-bubble \
    --disable-translate \
    --disable-features=Translate,TranslateUI,LanguageDetection,CalculateNativeWinOcclusion \
    --touch-events=enabled \
    --check-for-update-interval=31536000
  sleep 3
done
