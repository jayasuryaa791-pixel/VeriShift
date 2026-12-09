# VeriShift prototype starter

A narrow prototype: inspect one small COBOL batch program, translate it with Gemini, execute original and Python candidate with identical inputs, and compare observable behaviour.

## Stack
- Backend: FastAPI + Pydantic
- Frontend: React + TypeScript + Vite
- AI: Gemini API (key stays in `.env`)
- Reference runtime: GnuCOBOL
- Execution: separate containers

## Start
Backend (Python 3.11+):
```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload
```
Frontend (Node 20+):
```powershell
cd frontend
npm install
npm run dev
```
Copy `.env.example` to `.env` and add your Gemini key before implementing AI calls.

## Truthful status
This is a starter scaffold, not a completed platform. Health endpoint and frontend upload shell are implemented. Scanner, Gemini translation, runner, comparator, orchestration and review workflow are TODOs.

A passing finite test suite is evidence only for tested inputs; it does not prove equivalence. GnuCOBOL is the prototype oracle, not proof of IBM Enterprise COBOL compatibility.
