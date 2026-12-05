@echo off
if exist .venv\Scripts\python.exe (
  .venv\Scripts\python.exe main_web.py
) else (
  py -3.12 main_web.py
)
