from fastapi import FastAPI

app = FastAPI(title="AI CodeGuard")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
