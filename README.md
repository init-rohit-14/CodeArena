<p align="center"><img src="static/logo-mark.png" alt="CodeArena logo" height="100"></p>
<h1 align="center">CodeArena</h1>
<p align="center">Write. Run. Master.</p>

An online code judge that runs submitted code inside locked-down Docker containers.

## Screenshots
*Shown with sample data.*

### Login
![Login page](screenshots/login.png)

### Problems
![Problems dashboard](screenshots/home.png)

### Profile
![Profile page](screenshots/profile.png)

### Contest
![Contest page](screenshots/contest.png)

## Features
- Python, C, C++ and Java
- Run with custom input, or submit against hidden test cases
- Per test case result and run time
- Timed contests with standings and penalty
- Leaderboard, profile and submission history
- Admin panel to add, edit and delete problems and contests

## Tech stack
Flask, SQLite, Docker, CodeMirror, HTML/CSS/JavaScript

## Sandbox
Each run uses a fresh container with no network, limited memory, CPU and processes,
no Linux capabilities, a non-root user and a read-only filesystem (the submission
folder is writable only while compiling).

## Setup
Requires Python 3 and Docker (Docker Desktop on Windows).

```bash
docker pull python:3.13-slim
docker pull gcc:15
docker pull eclipse-temurin:25-jdk

pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000 and sign up. To make your account an admin:

```bash
python app.py admin <username>
```

## Limitations
This project is meant to run locally. Before exposing it to the internet it needs a
production server with HTTPS, CSRF tokens, rate limiting, a submission queue and a
separate judge machine.
