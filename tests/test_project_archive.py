import json
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from gns3_api import __main__ as cli
from gns3_api.course_resources import prepare_resources
from gns3_api.topology_build import (
    GNS3APIError, GNS3Client, TopologyError, build_topology, load_topology,
)


class ProjectArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "sample.gns3project"
        self.document = {
            "project_id": str(uuid4()), "name": "Lab 1",
            "topology": {
                "nodes": [
                    {"name": "PC", "node_id": "old1", "node_type": "docker",
                     "compute_id": "local", "properties": {
                         "image": "ghcr.io/myywee/client:lab1-no-cache", "start_command": "echo ok"
                     }},
                    {"name": "R", "node_id": "old2", "node_type": "dynamips",
                     "compute_id": "local", "properties": {
                         "image": "c3745-adventerprisek9-mz.124-15.T14.image"
                     }},
                ],
                "links": [{"link_id": "old", "nodes": [{"node_id": "old1"}, {"node_id": "old2"}]}],
            },
        }
        self.write_archive()
        self.client = Mock(spec=GNS3Client)
        self.client.list_projects.return_value = []
        self.client.import_project.return_value = {
            "project_id": "new", "name": "Lab 1", "status": "closed",
        }
        self.client.list_nodes.return_value = [
            dict(n, node_id=f"new-{n['name']}", status="stopped", console=5000 + i)
            for i, n in enumerate(self.document["topology"]["nodes"])
        ]
        self.client.list_links.return_value = [{"link_id": "new-link"}]
        for mock in (patch("gns3_api.topology_build.GNS3Client", return_value=self.client),
                     patch.object(cli, "PROJECTS_DIR", self.root), patch("builtins.print")):
            mock.start()
            self.addCleanup(mock.stop)

    def write_archive(self):
        with zipfile.ZipFile(self.path, "w") as z:
            z.writestr("project.gns3", json.dumps(self.document))
            z.writestr("project-files/example.cfg", "example")

    def test_cli_lookup_and_validation_are_offline(self):
        for value in ("sample", self.path.name, str(self.path)):
            self.assertEqual(cli._topology_path(Path(value)), self.path)
            self.assertEqual(cli.main(["topology", "validate", value]), 0)
        self.assertEqual(cli._topology_path(Path("lab1-start")),
                         cli.TOPOLOGIES_DIR / "lab1-start" / "topology.json")
        self.assertFalse(self.client.mock_calls)

    def test_invalid_archives_fail_before_replacement(self):
        self.path.write_bytes(b"not a zip")
        with self.assertRaises(TopologyError):
            build_topology(self.path)
        with zipfile.ZipFile(self.path, "w") as z:
            z.writestr("other.gns3", "{}")
        with self.assertRaisesRegex(TopologyError, "project.gns3"):
            build_topology(self.path)
        self.document["topology"]["nodes"].pop()
        self.write_archive()
        with self.assertRaisesRegex(TopologyError, "不存在的节点"):
            build_topology(self.path)
        self.assertFalse(self.client.mock_calls)

    def test_upload_uses_fresh_uuid_and_raw_archive(self):
        def request(method, url, **kwargs):
            project_id = url.split("/")[-2]
            self.assertNotEqual(str(UUID(project_id)), self.document["project_id"])
            self.assertEqual((method, url), ("POST", f"http://example/v2/projects/{project_id}/import"))
            self.assertEqual(kwargs["data"].read(), self.path.read_bytes())
            self.assertNotIn("json", kwargs)
            self.assertNotIn("files", kwargs)
            response = Mock(status_code=201)
            response.json.return_value = {"project_id": project_id}
            return response

        session = Mock()
        session.request.side_effect = request
        GNS3Client("http://example/v2", session).import_project(self.path)
        session.request.assert_called_once()

    def test_import_reads_runtime_ids_and_keeps_embedded_configs(self):
        original = self.path.read_bytes()
        self.client.list_nodes.return_value[0]["status"] = "started"
        with patch("gns3_api.topology_build.configure_nodes") as configure:
            state = build_topology(self.path)
            configure.assert_not_called()
        self.client.import_project.assert_called_once_with(self.path)
        self.client.open_project.assert_called_once_with("new")
        self.client.list_templates.assert_not_called()
        self.client.create_project.assert_not_called()
        self.client.create_node_from_template.assert_not_called()
        self.client.create_link.assert_not_called()
        self.client.update_node_properties.assert_not_called()
        self.client.stop_node.assert_called_once_with("new", "new-PC")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(state["nodes"]["PC"]["node_id"], "new-PC")
        self.assertEqual(state["link_ids"], ["new-link"])
        self.assertTrue(state["nodes_stopped"])
        self.assertEqual(json.loads((self.root / "sample/build_state.json").read_text()), state)

    def test_cancel_keeps_existing_project(self):
        self.client.list_projects.return_value = [{"name": "Lab 1", "project_id": "old"}]
        confirm = Mock(return_value=False)
        self.assertIsNone(build_topology(self.path, confirm_replace=confirm))
        confirm.assert_called_once_with("Lab 1")
        self.client.import_project.assert_not_called()
        self.client.remove_project.assert_not_called()

    def test_confirm_rebuild_custom_state_and_no_config(self):
        self.client.list_projects.side_effect = [[{"name": "Lab 1", "project_id": "old"}], []]
        target = self.root / "custom.json"
        state = build_topology(self.path, apply_config=False, state_path=target,
                               confirm_replace=lambda name: True)
        self.client.remove_project.assert_called_once_with("old")
        self.assertFalse(state["configured"])
        self.assertEqual(json.loads(target.read_text()), state)

    def test_incomplete_import_only_cleans_up_new_project(self):
        self.client.list_links.return_value = []
        with self.assertRaises(GNS3APIError):
            build_topology(self.path)
        self.client.delete_project.assert_called_once_with("new")
        self.assertFalse((self.root / "sample/build_state.json").exists())

    def test_state_cannot_overwrite_archive(self):
        with self.assertRaises(TopologyError):
            build_topology(self.path, state_path=self.path)
        self.assertFalse(self.client.mock_calls)

    def test_non_course_images_do_not_require_catalog_templates_or_compute_queries(self):
        _, topology = load_topology(self.path)
        for node in topology["nodes"]:
            node["properties"]["image"] = "custom"
        with patch("gns3_api.course_resources.LocalImportController") as controller:
            prepare_resources(topology, "http://example/v2", "http://example", self.root)
            self.assertFalse(controller.return_value.mock_calls)

    def test_bundled_router_image_is_not_downloaded(self):
        router = self.document["topology"]["nodes"][1]
        self.document["topology"] = {"nodes": [router], "links": []}
        self.write_archive()
        with zipfile.ZipFile(self.path, "a") as z:
            z.writestr("images/dynamips/" + router["properties"]["image"], b"test")
        _, topology = load_topology(self.path)
        with patch("gns3_api.course_resources.LocalImportController") as controller:
            api = controller.return_value
            api.get.return_value = [{"compute_id": "local", "connected": True}]
            prepare_resources(topology, "http://example/v2", "http://example", self.root)
            api.get.assert_called_once_with("/computes")
            api.upload.assert_not_called()

    def test_course_images_use_import_compute_without_templates(self):
        _, topology = load_topology(self.path)
        with patch("gns3_api.course_resources.LocalImportController") as controller:
            api = controller.return_value
            tag = topology["nodes"][0]["properties"]["image"]
            router = topology["nodes"][1]["properties"]["image"]
            api.get.side_effect = {
                "/computes": [{"compute_id": c, "connected": True} for c in ("local", "vm")],
                "/computes/vm/docker/images": [{"image": tag}],
                "/computes/local/dynamips/images": [{"path": router, "filesize": 123, "md5sum": "abc"}],
            }.__getitem__
            api.images.return_value = {tag}
            prepare_resources(topology, "http://example/v2", "http://example", self.root)
            api.templates.assert_not_called()
            api.create.assert_not_called()
            api.upload.assert_not_called()
