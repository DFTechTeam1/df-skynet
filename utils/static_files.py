from fastapi.staticfiles import StaticFiles


class NoStoreFiles(StaticFiles):
    """no-store: Cloudflare and browsers must not serve a stored image after it is replaced or deleted (temp copies go once the request is done)."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store"
        return response
