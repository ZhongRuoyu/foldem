# Foldem

A browser cardroom for two to ten people playing no-limit Texas Hold'em.
Each seat starts with 1,000 play chips.
The blinds are 5 and 10 chips, and anyone with the table code can watch.
Foldem uses the [Poker TDA rules][tda] for betting and showdowns.

Each server can host up to 100 tables.
Tables stay open while anyone is seated or watching.
Once everyone leaves, a table expires after five minutes if nobody has ever
taken a seat, or after an hour if someone has.

> **I oppose gambling.**
> I built Foldem so my friends and I could play poker purely for fun.
> Please play responsibly and keep real money out of the game.

## Run with Python

Foldem runs on Python 3.11 or later with an asyncio ASGI server that supports
WebSockets.
For example, use [uv] to start [Uvicorn][uvicorn] with Foldem from [PyPI][pypi].

```sh
uvx --with foldem --with websockets uvicorn foldem:create_app
```

Alternatively, use pip in a virtual environment.

```sh
python -m pip install foldem uvicorn websockets
uvicorn foldem:create_app
```

Keep a single worker so all players share the same in-memory tables.

## Play with Docker

Run the published Foldem image from [Docker Hub][docker-hub].

```sh
docker run --rm -p 8000:8000 zhongruoyu/foldem:latest
```

The same image is available from [GitHub Container Registry][ghcr] as
`ghcr.io/zhongruoyu/foldem:latest`.

Give friends on the same network your computer's address
(e.g., `http://<host>:8000`) and the eight-digit table code.
Take a seat and select "Ready" before each hand.

Foldem keeps tables in memory, so restarting the container clears them.

## Deploy to Cloudflare Workers

For online play, deploy Foldem to Cloudflare Workers.
Each table has a [Durable Object][durable-objects] that saves the game
across restarts.
Anyone with the deployment URL can create tables.
Check [Cloudflare's pricing][durable-objects-pricing] before deploying.

With uv and Node.js installed, run these commands from a
[source checkout][source] to deploy.

```sh
uv run pywrangler login
uv run pywrangler deploy
```

To preview the Worker locally, run `uv run pywrangler dev`.

## Development

Install Foldem with `uv add foldem` or `python -m pip install foldem`.
Use `foldem.cards.rank_hand` for rankings and `foldem.table.Table` for games.
To replay a game, use the same player IDs, decks, timestamps, and actions.

The [browser client][client] uses the HTTP API under `/api/tables` to create
tables, take seats, and make moves.
It receives live table views over WebSockets.

From a [source checkout][source], run the Python tests with `uv run pytest`.

## License

Foldem is licensed under the [MIT License](LICENSE).

[tda]: https://www.pokertda.com/view-poker-tda-rules/
[uv]: https://docs.astral.sh/uv/
[uvicorn]: https://uvicorn.dev/
[pypi]: https://pypi.org/project/foldem/
[docker-hub]: https://hub.docker.com/r/zhongruoyu/foldem
[ghcr]: https://github.com/ZhongRuoyu/foldem/pkgs/container/foldem
[durable-objects]: https://developers.cloudflare.com/durable-objects/
[durable-objects-pricing]: https://developers.cloudflare.com/durable-objects/platform/pricing/
[source]: https://github.com/ZhongRuoyu/foldem
[client]: https://github.com/ZhongRuoyu/foldem/blob/HEAD/src/foldem/static/app.js
