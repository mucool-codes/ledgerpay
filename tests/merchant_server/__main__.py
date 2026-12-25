import uvicorn

if __name__ == "__main__":
    uvicorn.run("tests.merchant_server.app:app", host="0.0.0.0", port=8091)  # noqa: S104
