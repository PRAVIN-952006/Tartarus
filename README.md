# TARTARUS

TARTARUS is an open-source image steganalysis project for learning how to find hidden messages, embedded files, and metadata in capture-the-flag (CTF) images. It is being built for OpenCode ’26, GeekHaven IIIT Allahabad’s month-long open-source event. [OpenCode ’26](https://events.geekhaven.in/) · [OpenCode on GitHub](https://github.com/opencodeiiita)

> **New here?** Read [CONTRIBUTING.md](CONTRIBUTING.md) and the [AI Policy](AI_POLICY.md) before you claim an issue.

## What we're building

The planned workflow starts with an image upload and an optional password. A FastAPI service validates the image and queues it for analysis. A background worker inspects its metadata and image data, while the results page reports findings as each tool finishes. The planned retention period for uploads and results is 24 hours.

The repository starts with a folder structure and locked dependencies. The frontend app, API, Docker Compose setup, and CI are contributor issues. You can install the dependencies now or start with an onboarding, design, sample, or documentation issue as it opens.

## Set up your fork

Install [Git](https://git-scm.com/downloads), [Node.js](https://nodejs.org/en/download) 22.13 or later in the 22.x series or Node.js 24.x, and [uv](https://docs.astral.sh/uv/getting-started/installation/). The backend uses Python 3.12, which uv can download for you.

Fork the [Tartarus repository](https://github.com/opencodeiiita/Tartarus), then replace `YOUR_USERNAME` with your GitHub username:

```sh
git clone https://github.com/YOUR_USERNAME/Tartarus.git
cd Tartarus
git remote add upstream https://github.com/opencodeiiita/Tartarus.git
```

### Frontend

From the repository root, install the versions recorded in `package-lock.json` and verify Vite is available:

```sh
cd frontend
npm ci
npm exec -- vite --version
```

On Windows, use `npm.cmd` in place of `npm` if PowerShell blocks `npm.ps1`.

### Backend

From the repository root, install the Python dependencies from `uv.lock` and verify they import:

```sh
cd backend
uv sync --locked
uv run --locked python -c "import fastapi, numpy, PIL, pymongo, redis, rq; print('Backend dependencies OK')"
```

`uv sync` creates `backend/.venv` and downloads Python 3.12 if needed. `uv run` uses that environment automatically. Keep the dependency manifests and lockfiles in Git so every contributor can recreate the setup on their machine. Don't commit `.venv/`, `node_modules/` or `.env` files.

## Run with Docker

Make sure [Docker](https://docs.docker.com/get-docker/) with Compose v2 (`docker compose`) is installed and running, then start the full stack (`web`, `api`, `worker`, `redis`, and `mongo`) from the repository root:

```sh
docker compose up --build
```

You can also use the `Makefile` shortcuts from the repository root:

| Command | What it does |
| --- | --- |
| `make up` | Builds images and starts all five services (`web`, `api`, `worker`, `redis`, `mongo`). |
| `make down` | Stops and removes the containers while keeping the named volumes intact. |
| `make logs` | Streams combined logs from all running services. |
| `make reset` | Stops containers and **deletes the development volumes (`mongo_data` and `uploads_data`) and all of their data**. |

### Verify the stack

Once all services are up, check container health and confirm the frontend dev server proxies `/api/health` to the FastAPI backend:

```sh
docker compose ps
curl -i http://localhost:5173/api/health
```

`docker compose ps` should show `redis`, `mongo`, and `api` as `healthy` with `web` and `worker` running, and the `curl` request should return `HTTP/1.1 200 OK` with a JSON payload containing `"status":"ok"`. You can open the frontend at `http://localhost:5173` and the API docs at `http://localhost:8000/docs`.

## Where to work

| Path | What belongs here |
| --- | --- |
| [`frontend/`](frontend/) | React, Vite, Tailwind CSS, and React Router. Use `src/pages/`, `src/components/`, `src/hooks/`, `src/lib/`, and `src/styles/`. |
| [`backend/`](backend/) | FastAPI, MongoDB, Redis, and RQ. Use `app/api/` for routes, `app/analyzers/` for image analysis, `app/workers/` for jobs, and `tests/` for tests. |
| [`samples/`](samples/) | Original, harmless images for testing the analysis pipeline. See [`samples/README.md`](samples/README.md). |
| [`docs/wiki/`](docs/wiki/) | Markdown articles about image formats and steganography. |
| [`design/`](design/) | Logo, visual identity, and interface design submissions. See [`design/README.md`](design/README.md). |
| [`contributors/`](contributors/) | One Markdown file per contributor for the onboarding issue. See [`contributors/README.md`](contributors/README.md). |

## Pick an issue and open a PR

1. Find an open task on [GitHub Issues](https://github.com/opencodeiiita/Tartarus/issues). Check its prerequisites, submission type, and deadline before you start.
2. For **first-come** issues, comment `/claim <word>` using the word shared in the `#tartarus` channel on the OpenCode Discord. Work on one first-come issue in this repository at a time and open your PR within 48 hours of assignment (mentors may grant one 12-hour extension). If the time runs out, the issue is released and you can't claim it again. Comment `/unclaim` if you can't continue. **Open-for-all** and **competitive** issues need no claim. For competitive issues, submit before the listed deadline. The winning submission earns the points.
3. Create a branch from the latest `main`. Keep your changes focused on the issue and run the checks in its description.
4. Open a PR against `main`. The first line of its description must be `Issue: #<number>` and the second line `Closes #<number>`, using the number shown on GitHub. Fill in the PR template, explain your work and how you checked it in your own words, and update the same PR after review.

You may use AI tools, but you must understand and be able to explain everything you submit. Say how you used AI in your PR. Code you can't explain gets no points (see the [AI Policy](AI_POLICY.md)). For 40- and 50-point issues, be ready for a short Discord call to explain your work. Ask project questions in the `#tartarus` channel on the OpenCode Discord.

For the onboarding issue, create only `contributors/<github_username>.md`. Include your name, GitHub username, college and year, why you joined, and your favourite security topic.

Full step-by-step instructions, including how to fix merge conflicts, are in [CONTRIBUTING.md](CONTRIBUTING.md).

## OpenCode ’26 roadmap

| Planned dates | Focus |
| --- | --- |
| 13–19 Dec 2026 | Onboarding, design, and project foundation |
| 20–26 Dec 2026 | Image upload, background jobs, and image analysis |
| 27 Dec 2026–2 Jan 2027 | Results, visualisations, and live progress |
| 3–9 Jan 2027 | Interface polish, defensive checks, and documentation |
| 10–17 Jan 2027 | End-to-end tests, deployment, and project demo |

Follow GitHub issue descriptions and OpenCode announcements for release times, prerequisites, and deadlines.

## Sample data and safety

Use original images with harmless flags such as `TARTARUS{example}`. Keep personal data, real credentials, and malware out of the sample corpus. Treat all uploaded content as data and test only on your local instance. Read [SECURITY.md](SECURITY.md) for the full safety rules and how to report a vulnerability.

## Community

- [Contributing guide](CONTRIBUTING.md)
- [AI Policy](AI_POLICY.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Security policy](SECURITY.md)

## Credits and licence

TARTARUS takes inspiration from the [Aperi’Solve steganalysis platform](https://github.com/Zeecka/AperiSolve) (MIT licence). TARTARUS is written from scratch by OpenCode contributors, and no Aperi’Solve code is copied.

TARTARUS is released under the [MIT License](LICENSE).
