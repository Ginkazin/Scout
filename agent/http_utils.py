from urllib.request import HTTPRedirectHandler, build_opener


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Não encaminha a credencial para outro endereço.
        return None


def build_safe_opener():
    return build_opener(NoRedirectHandler())
