@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title WineRadar

echo ============================================
echo   WineRadar - 와인 직구 실구매가 비교
echo ============================================

rem 1) Python 찾기 (py 런처 우선)
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo [오류] Python 3.10 이상이 필요합니다.
  echo https://www.python.org/downloads/ 에서 설치할 때
  echo "Add python.exe to PATH" 를 꼭 체크하세요.
  pause
  exit /b 1
)

rem 2) 처음 한 번: 가상환경 만들고 패키지 설치
if not exist ".venv\Scripts\python.exe" (
  echo [1/3] 가상환경을 만드는 중...
  %PY% -m venv .venv || (echo [오류] 가상환경 생성 실패 & pause & exit /b 1)
)
echo [2/3] 필요한 패키지 확인 중... (처음에는 1~2분 걸립니다)
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || (echo [오류] 패키지 설치 실패 & pause & exit /b 1)

if not exist ".env" copy ".env.example" ".env" >nul

rem 3) 서버 실행 + 브라우저 열기
echo [3/3] 서버를 시작합니다: http://localhost:8000
echo       처음이면 화면 오른쪽 위 "전체 수집" 버튼을 눌러 데이터를 모으세요.
echo       종료하려면 이 창을 닫거나 Ctrl+C 를 누르세요.
start "" cmd /c "timeout /t 4 >nul & start http://localhost:8000"
".venv\Scripts\python.exe" -m app.cli serve --host 127.0.0.1 --port 8000
pause
