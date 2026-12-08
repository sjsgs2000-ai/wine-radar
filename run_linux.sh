#!/usr/bin/env bash
# WineRadar 실행 (Mac / Linux)
set -e
cd "$(dirname "$0")"

echo "============================================"
echo "  WineRadar - 와인 직구 실구매가 비교"
echo "============================================"

PY=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    PY="$cand"; break
  fi
done
if [ -z "$PY" ]; then
  echo "[오류] Python 3.10 이상이 필요합니다: https://www.python.org/downloads/"
  read -r -p "Enter 키를 누르면 닫힙니다" _; exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "[1/3] 가상환경을 만드는 중..."
  "$PY" -m venv .venv
fi
echo "[2/3] 필요한 패키지 확인 중... (처음에는 1~2분 걸립니다)"
.venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt

[ -f .env ] || cp .env.example .env

URL="http://localhost:8000"
echo "[3/3] 서버를 시작합니다: $URL"
echo "      처음이면 화면 오른쪽 위 '전체 수집' 버튼을 눌러 데이터를 모으세요."
echo "      종료: Ctrl+C"
( sleep 4; if command -v open >/dev/null 2>&1; then open "$URL"; elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1; fi ) &
exec .venv/bin/python -m app.cli serve --host 127.0.0.1 --port 8000
