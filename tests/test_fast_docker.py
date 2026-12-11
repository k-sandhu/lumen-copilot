"""Compose and Nginx config contracts for the local fast runtime (issue #649)."""

import json
import re
import shlex
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def resolve(*files: str) -> dict:
    command = ["docker", "compose", "-p", "fast-mode-contract"]
    for filename in files:
        command.extend(["-f", str(ROOT / filename)])
    command.extend(["config", "--format", "json", "--no-env-resolution"])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def nginx_directives(config: str) -> list[tuple[int, list[str]]]:
    """Read directive arguments and scope depth, ignoring comments and quotes."""
    lexer = shlex.shlex(config, posix=True, punctuation_chars="{};")
    lexer.whitespace_split = True
    lexer.escape = ""  # Nginx keeps unquoted backslashes, e.g. a regex \.
    directives = []
    depth = 0
    words: list[str] = []
    for token in lexer:
        # shlex groups adjacent punctuation, such as nested closing braces.
        parts = list(token) if token and set(token) <= set("{};") else [token]
        for part in parts:
            if part in ("{", ";"):
                assert words, "empty Nginx directive"
                directives.append((depth, words))
                words = []
                if part == "{":
                    depth += 1
            elif part == "}":
                assert not words and depth > 0, "unbalanced Nginx context"
                depth -= 1
            else:
                words.append(part)
    assert depth == 0 and not words, "unfinished Nginx directive or context"
    return directives


def server_locations(config: str) -> list[tuple[str, str, dict[str, list[list[str]]]]]:
    """Return (modifier, pattern, directives) for each location of the one server."""
    locations: list[tuple[str, str, dict[str, list[list[str]]]]] = []
    servers = 0
    current: dict[str, list[list[str]]] | None = None
    for depth, words in nginx_directives(config):
        if depth == 0:
            servers += words[0] == "server"
            current = None
        elif depth == 1:
            current = None
            if words[0] == "location":
                modifier, pattern = (words[1], words[2]) if len(words) == 3 else ("", words[1])
                current = {}
                locations.append((modifier, pattern, current))
        else:
            assert (
                current is not None and words[0] != "location"
            ), "nested locations are outside this matcher's model"
            current.setdefault(words[0], []).append(words[1:])
    assert servers == 1, "expected exactly one server block"
    return locations


def select_location(
    locations: list[tuple[str, str, dict[str, list[list[str]]]]], uri: str
) -> dict[str, list[list[str]]]:
    """Nginx location selection: exact, longest prefix (^~ stops), regex, prefix."""
    prefix = None
    for modifier, pattern, body in locations:
        if modifier == "=" and uri == pattern:
            return body
        if modifier in ("", "^~") and uri.startswith(pattern):
            if prefix is None or len(pattern) > len(prefix[1]):
                prefix = (modifier, pattern, body)
    if prefix is not None and prefix[0] == "^~":
        return prefix[2]
    for modifier, pattern, body in locations:
        if modifier in ("~", "~*"):
            flags = re.IGNORECASE if modifier == "~*" else 0
            if re.search(pattern, uri, flags):
                return body
    assert prefix is not None, f"no location matches {uri}"
    return prefix[2]


class NginxLoggingContract(unittest.TestCase):
    def test_request_logs_are_suppressed_in_every_context(self) -> None:
        configs = sorted((ROOT / "frontend").glob("nginx*.conf"))
        self.assertTrue(configs, "no frontend Nginx configs checked")
        for config in configs:
            directives = nginx_directives(config.read_text(encoding="utf-8"))
            for name, destination in (("access_log", "off"), ("error_log", "/dev/null")):
                with self.subTest(config=config.name, logger=name):
                    logs = [(depth, words[1:]) for depth, words in directives if words[0] == name]
                    self.assertIn(
                        (0, [destination]),
                        logs,
                        f"{name} must be suppressed at HTTP scope, before server selection",
                    )
                    for depth, args in logs:
                        self.assertEqual(
                            args[0], destination, f"{name} enabled at scope depth {depth}"
                        )


class NginxStaticFallbackContract(unittest.TestCase):
    """Issue #918: only navigations fall back to the SPA shell; files 404."""

    def setUp(self) -> None:
        config = ROOT / "frontend" / "nginx.fast.conf"
        self.locations = server_locations(config.read_text(encoding="utf-8"))

    def fallback(self, uri: str) -> str:
        body = select_location(self.locations, uri)
        self.assertNotIn("proxy_pass", body, f"{uri} must be served statically")
        (try_files,) = body["try_files"]
        return try_files[-1]

    def test_missing_static_files_are_real_404s(self) -> None:
        for uri in (
            "/assets/index-StaleHash.js",
            "/assets/index-StaleHash.css",
            "/assets/nested/font.woff2",
            "/favicon.ico",
            "/robots.txt",
            "/manifest.webmanifest",
            "/logo.svg",
            "/LOGO.PNG",
            "/runs/main.js",
            "/index-StaleHash.js.map",
            "/config.json",
        ):
            with self.subTest(uri=uri):
                self.assertEqual(self.fallback(uri), "=404")

    def test_navigation_routes_keep_the_spa_fallback(self) -> None:
        for uri in (
            "/",
            "/runs",
            "/runs/7f3c2a90-1b2c-4d5e-8f90-123456789abc",
            "/assistants/new",
            "/settings",
            "/docs/specs/0001-open-decisions",
            "/features/sourcemap",  # an unescaped regex "." would 404 this
            "/unknown/route",
        ):
            with self.subTest(uri=uri):
                self.assertEqual(self.fallback(uri), "/index.html")

    def test_hashed_assets_keep_their_long_lived_cache(self) -> None:
        body = select_location(self.locations, "/assets/index-Abc123.js")
        headers = [" ".join(args) for args in body.get("add_header", [])]
        self.assertTrue(
            any(h.startswith("Cache-Control") and "immutable" in h for h in headers),
            "a static-extension rule must not shadow the /assets/ cache policy",
        )

    def test_backend_paths_still_proxy_even_with_file_extensions(self) -> None:
        for uri in ("/api/v1/export.json", "/health", "/ws/chat"):
            with self.subTest(uri=uri):
                self.assertIn("proxy_pass", select_location(self.locations, uri))


class FastDockerContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base = resolve("docker-compose.yml")
        cls.fast = resolve("docker-compose.yml", "docker-compose.fast.yml")

    def test_runtime_has_no_application_source_or_dependency_mounts(self) -> None:
        for name in ("backend", "worker", "beat", "frontend"):
            with self.subTest(service=name):
                self.assertEqual(self.fast["services"][name].get("volumes", []), [])

    def test_fast_mode_preserves_datastores_ports_and_trust_networks(self) -> None:
        for name in ("postgres", "redis", "minio", "opensearch"):
            self.assertEqual(self.fast["services"][name], self.base["services"][name])
        for name in ("frontend", "backend"):
            self.assertEqual(
                self.fast["services"][name]["ports"], self.base["services"][name]["ports"]
            )
        for name in ("backend", "worker"):
            self.assertEqual(
                self.fast["services"][name]["networks"],
                self.base["services"][name]["networks"],
            )
        for name in ("pgdata", "redisdata", "miniodata", "osdata"):
            self.assertEqual(self.fast["volumes"][name], self.base["volumes"][name])

    def test_api_has_no_reload_and_worker_has_explicit_small_concurrency(self) -> None:
        api = self.fast["services"]["backend"]["command"]
        self.assertNotIn("--reload", api)
        self.assertEqual(api[api.index("--workers") + 1], "2")
        worker = self.fast["services"]["worker"]["command"]
        self.assertIn("--concurrency=2", worker)
        self.assertEqual(self.fast["services"]["backend"]["stop_grace_period"], "30s")
        self.assertEqual(self.fast["services"]["worker"]["stop_grace_period"], "1m0s")

    def test_static_frontend_build_and_liveness_are_explicit(self) -> None:
        frontend = self.fast["services"]["frontend"]
        self.assertEqual(frontend["build"]["dockerfile"], "frontend/Dockerfile.fast")
        self.assertIn("/_frontend_health", " ".join(frontend["healthcheck"]["test"]))
        self.assertNotIn("dev", frontend.get("command") or [])


class NginxStaticDeliveryContract(unittest.TestCase):
    """Issue #926: precompressed, long-cached hashed assets; revalidated shell."""

    def setUp(self) -> None:
        config = (ROOT / "frontend" / "nginx.fast.conf").read_text(encoding="utf-8")
        self.directives = nginx_directives(config)

    def server(self, name: str) -> list[list[str]]:
        return [words[1:] for depth, words in self.directives if depth == 1 and words[0] == name]

    def location(self, path: str) -> list[list[str]]:
        """Directives of the server location whose last argument is ``path``."""
        body: list[list[str]] | None = None
        for depth, words in self.directives:
            if depth == 1:
                if body is not None:
                    return body
                if words[0] == "location" and words[-1] == path:
                    body = []
            elif depth == 2 and body is not None:
                body.append(words)
        self.assertIsNotNone(body, f"no location for {path}")
        return body or []

    def test_precompressed_files_are_served_with_dynamic_gzip_as_fallback(self) -> None:
        self.assertIn(["on"], self.server("gzip_static"))
        self.assertIn(["on"], self.server("gzip"))
        self.assertIn(["on"], self.server("gzip_vary"))
        (types,) = self.server("gzip_types")
        for mime in ("text/css", "application/javascript", "application/json", "image/svg+xml"):
            self.assertIn(mime, types)

    def test_sendfile_responses_coalesce_headers_and_body(self) -> None:
        self.assertIn(["on"], self.server("tcp_nopush"))

    def test_hashed_assets_get_one_immutable_year_long_cache_header(self) -> None:
        body = self.location("/assets/")
        cache = [w[1:] for w in body if w[0] == "add_header" and w[1].lower() == "cache-control"]
        self.assertEqual(cache, [["Cache-Control", "public, max-age=31536000, immutable"]])
        self.assertNotIn("expires", [w[0] for w in body], "one Cache-Control line, no Expires")

    def test_spa_shell_is_always_revalidated(self) -> None:
        body = self.location("/")
        self.assertIn(["add_header", "Cache-Control", "no-cache"], body)

    def test_build_stage_precompresses_text_assets_at_max_level(self) -> None:
        lines = (ROOT / "frontend" / "Dockerfile.fast").read_text(encoding="utf-8")
        build, runtime = lines.split("FROM nginx", 1)
        after_build = build.split("RUN pnpm build", 1)[1]
        self.assertRegex(after_build, r"RUN find dist ")
        self.assertIn("gzip -9 -c", after_build)
        for ext in ("js", "css", "html", "svg", "json"):
            self.assertIn(f"-name '*.{ext}'", after_build)
        self.assertIn("COPY --from=build /repo/frontend/dist/ /usr/share/nginx/html/", runtime)


if __name__ == "__main__":
    unittest.main()
