#!/bin/bash
# WineRadar 실행 (Mac): Finder에서 더블클릭
cd "$(dirname "$0")" || exit 1
exec ./run_linux.sh
