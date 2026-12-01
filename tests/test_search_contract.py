import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
MCP_SOURCE = REPO / "vendor" / "k8s-deployment" / "index.ts"


class SearchContractTests(unittest.TestCase):
    def test_routing_page_exclusion_covers_generated_project_index(self):
        source = MCP_SOURCE.read_text()

        self.assertIn("const ROUTING_PAGE_EXCLUSION", source)
        self.assertIn("'projects'", source)
        self.assertEqual(source.count("conditions.push(ROUTING_PAGE_EXCLUSION)"), 2)

    def test_routing_page_exclusion_is_null_safe(self):
        # T-110 drill finding: NULL title/type made the NOT(...) predicate NULL
        # and silently dropped every capture_thought row from default search.
        source = MCP_SOURCE.read_text()

        self.assertIn("lower(COALESCE(metadata->>'title', ''))", source)
        self.assertIn("COALESCE(metadata->>'type', '') = 'index'", source)
        self.assertNotIn("lower(metadata->>'title') IN", source)

    def test_auth_is_header_only_and_timing_safe(self):
        # spec 001 T-107: no query-param key path (leaks into access logs);
        # comparison must route through the timing-safe digest match.
        source = MCP_SOURCE.read_text()

        self.assertNotIn('searchParams.get("key")', source)
        self.assertIn('c.req.header("x-brain-key")', source)
        self.assertIn("timingSafeKeyMatch", source)
        self.assertNotIn("provided !== MCP_ACCESS_KEY", source)


class BuildIdentityContractTests(unittest.TestCase):
    """spec 001 T-108: deploy verification must compare the RUNNING build's
    SHA (not the repo checkout) against the intended SHA."""

    VENDOR = REPO / "vendor" / "k8s-deployment"

    def test_server_exposes_baked_build_sha(self):
        source = MCP_SOURCE.read_text()
        self.assertIn('Deno.env.get("BUILD_SHA")', source)
        self.assertIn('"/healthz"', source)

    def test_dockerfile_bakes_git_sha(self):
        dockerfile = (self.VENDOR / "Dockerfile").read_text()
        self.assertIn("ARG GIT_SHA", dockerfile)
        self.assertIn("ENV BUILD_SHA=$GIT_SHA", dockerfile)

    def test_compose_passes_build_arg(self):
        compose = (REPO / "compose" / "docker-compose.yml").read_text()
        self.assertIn("GIT_SHA: ${GIT_SHA:-dev}", compose)

    def test_ship_script_compares_served_vs_intended(self):
        ship = (REPO / "ops" / "ship-mcp.sh").read_text()
        self.assertIn("/healthz", ship)
        self.assertIn("GIT_SHA=$intended_sha docker compose up", ship)
        self.assertIn('served_build" != "$intended_sha', ship)
        self.assertIn("SUCCESS · mcp=", ship)
        self.assertIn("docker restart nginx-proxy", ship)


if __name__ == "__main__":
    unittest.main()
