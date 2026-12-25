import uvicorn

if __name__ == "__main__":
    uvicorn.run("services.mock_acquirer.app:app", host="0.0.0.0", port=8090)  # noqa: S104
