# web/

Servidor Flask e painel do *Lapida*. Instalação, configuração e uso: veja o
[README da raiz](../README.md). Notas técnicas: [AGENTS.md](../AGENTS.md).

- `app.py`: rotas, jobs, worker da automação (`python web/app.py`, porta 5000).
- `templates/dashboard.html`: o painel.
- `start.ps1` / `install-service.ps1` / `restart.ps1`: Windows (primeiro plano / tarefa agendada / reiniciar).
- `tests/`: `python -m unittest discover -s web/tests`.
