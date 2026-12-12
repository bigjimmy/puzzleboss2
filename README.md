# Puzzleboss 2000

Puzzle hunt management system: round/puzzle tracker, solver coordination, Google Sheets / Discord integration, an activity-tracking bot, and an AI chat assistant (PuzzBot). Built by this team for the [MIT Mystery Hunt](https://www.mit.edu/~puzzle/) and similar events.

**Owner**: Benjamin O'Connor (benoc@alum.mit.edu)

## Quick start

```bash
docker-compose up --build
```

Then visit <http://localhost?assumedid=testuser>.

See [docker/README.md](docker/README.md) for the full local-development guide.

## Documentation map

Pick the doc that matches what you're trying to do:

| If you are… | Read |
|---|---|
| A new team setting up Puzzleboss for your hunt | [docs/SETUP.md](docs/SETUP.md) |
| Taking over as admin for an existing team | [docs/OPERATIONS.md](docs/OPERATIONS.md) |
| Trying to fix a broken system **right now** | [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |
| Developing on Puzzleboss (architecture, conventions) | [CLAUDE.md](CLAUDE.md) |
| Working with Docker locally | [docker/README.md](docker/README.md) |
| Working on the Apps Script add-on | [docs/apps-script-deployment.md](docs/apps-script-deployment.md) |

Companion repo: [puzzleboss2-infra](https://github.com/benoc617/puzzleboss2-infra) — Terraform, Grafana dashboards, production operations runbook. It is private; ask the maintainers for access.

## License & contributions

Contributions welcome via PR. Licensed under the [MIT License](LICENSE).
