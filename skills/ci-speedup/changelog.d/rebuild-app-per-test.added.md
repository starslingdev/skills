- **2026-12-07** — OPT119 reports a function-scoped pytest fixture that rebuilds the web
  app for every test (an app factory, `FastAPI(` / `Flask(` / `Starlette(`, or
  `include_router` / `register_blueprint` in a loop) on a drilled pytest step. The lead is
  unsized; a `--durations` table where setup is longer than the call for most tests shows
  the summed setup as an uncredited ceiling, and a complete (`--durations=0`) table where
  call time dominates withholds that step. Only fixtures the step's working directory can load count, and
  session- and module-scoped fixtures stay quiet (#582).
