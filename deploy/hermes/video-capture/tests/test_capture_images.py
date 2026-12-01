import importlib.util
import unittest
from pathlib import Path


class CaptureImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("same_runtime", Path(__file__).resolve().parents[1] / "docker/same_runtime.py")
        cls.images = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.images)

    def image(self, *, label="first", command="service", layer="layer-a"):
        return {"RootFS": {"Layers": [layer]},
                "Config": {"Labels": {"build": label}, "Cmd": [command], "Env": ["HOME=/capture"]}}

    def test_build_metadata_alone_does_not_require_recreation(self):
        self.assertEqual(self.images.runtime_signature(self.image(label="old")),
                         self.images.runtime_signature(self.image(label="new")))

    def test_changed_command_or_files_requires_an_update(self):
        signature = self.images.runtime_signature(self.image())
        self.assertNotEqual(signature, self.images.runtime_signature(self.image(command="other")))
        self.assertNotEqual(signature, self.images.runtime_signature(self.image(layer="layer-b")))


if __name__ == "__main__":
    unittest.main()
