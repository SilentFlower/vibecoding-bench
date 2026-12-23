"""联合发布必须保存真实配置 ID 与仓库 digest，失败不产生可部署半批清单。"""
import gzip
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import manage
from agy_auth import (
    CANDIDATE_161_BYTES, CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_161_VERSION,
    CANDIDATE_BYTES, CANDIDATE_SHA256, CANDIDATE_VERSION,
)


class PublicationTests(unittest.TestCase):
    """用受控 Docker 边界验证发布、下载与离线交付，绝不访问真实仓库。"""

    def setUp(self) -> None:
        """准备两种不同 digest 的同批镜像及隔离 Action 元数据。

        :return: None
        """
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.input = self.root / "local.json"
        self.output = self.root / "release.json"
        self.bundle = self.root / "images.tar.gz"
        asset_161 = {'available': True, 'source_version': CANDIDATE_161_VERSION,
                     'bytes': CANDIDATE_161_BYTES, 'sha256': CANDIDATE_161_SHA256}
        self.manifest = {"schema": 3, "bridge_protocol": 1, "layout_version": 1,
            "release": "ci-123-1", "parent_revision": "a" * 40, "gateway_revision": "b" * 40,
            "dirty_worktree": False, "source_content_sha256": "c" * 64,
            'agy_auth': dict(asset_161),
            'agy_native_161_candidate': dict(asset_161),
            "images": {role: {"reference": f"vibebench-v3-{role}:v3-ci-123-1",
                "digest": "sha256:" + value * 64,
                "config_digest": "sha256:" + ("5" if role == "control" else "6") * 64, "platform": "linux/amd64"}
                for role, value in (("control", "1"), ("account", "2"))}}
        self.input.write_text(json.dumps(self.manifest))
        environment = patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/v3",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "V3_PUBLISH_CONFIRMED": "true",
            "GITHUB_WORKFLOW_REF": "SilentFlower/vibecoding-bench/.github/workflows/v3-release.yml@refs/heads/v3",
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
            "GITHUB_REPOSITORY_OWNER": "SilentFlower", "GITHUB_REPOSITORY": "SilentFlower/vibecoding-bench"})
        environment.start()
        self.addCleanup(environment.stop)

    def _image(self, role):
        reference = f"ghcr.io/silentflower/flower2api-{role}"
        return {"Id": self.manifest["images"][role]["digest"], "Os": "linux", "Architecture": "amd64",
            "RepoDigests": [reference + "@sha256:" + ("3" if role == "control" else "4") * 64],
            "Config": {"Labels": {"vibebench.product": "v3", "vibebench.role": role,
                'vibebench.agy-runtime-protocol': '1', 'vibebench.agy-runtime-source-sha256': CANDIDATE_161_SHA256,
                'vibebench.agy-auth-source-sha256': CANDIDATE_161_SHA256,
                CANDIDATE_161_LABEL: 'agy_tui',
                "vibebench.release": "ci-123-1", "vibebench.parent-revision": "a" * 40,
                "vibebench.gateway-revision": "b" * 40}}}

    def _command(self, *args, **kwargs):
        if args[:3] == ("docker", "image", "inspect"):
            role = "control" if "control" in args[3] else "account"
            return json.dumps([self._image(role)])
        return ""

    def _publish(self, command=None):
        process = Mock(stdout=io.BytesIO(b"synthetic docker image package"))
        process.wait.return_value = 0
        process.poll.return_value = 0
        missing = SimpleNamespace(returncode=1, stdout="[]", stderr="No such image")
        with patch.object(manage, "command", side_effect=command or self._command), patch.object(manage.subprocess, "run", return_value=missing), patch.object(manage.subprocess, "Popen", return_value=process):
            return manage.publish(self.input, self.output, self.bundle)

    def test_completed_publication_keeps_config_and_registry_digest_distinct(self) -> None:
        """两件成功后才保存清单，镜像包来自同一组正式引用。

        :return: None
        """
        original = self.input.read_bytes()
        result = self._publish()
        self.assertEqual(json.loads(self.output.read_text()), result)
        self.assertEqual(self.input.read_bytes(), original)
        for role in ("control", "account"):
            entry = result["images"][role]
            self.assertEqual(entry["digest"], self.manifest["images"][role]["digest"])
            self.assertNotEqual(entry["digest"], entry["registry_digest"])
            self.assertEqual(entry["reference"], f"ghcr.io/silentflower/flower2api-{role}:v3-ci-123-1")
        self.assertEqual(gzip.decompress(self.bundle.read_bytes()), b"synthetic docker image package")
        self.assertEqual(result["bundle"]["sha256"], manage._file_sha256(self.bundle))
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_missing_agy_asset_rejects_before_docker_publication(self) -> None:
        """缺失能力、仍声明已退役 1.5.20 或携带 agy_native_candidate 均在镜像推送和发布标记之前拒绝。@return 无。"""
        legacy_1520 = {'available': True, 'source_version': CANDIDATE_VERSION, 'bytes': CANDIDATE_BYTES, 'sha256': CANDIDATE_SHA256}
        cases = [
            {'agy_auth': None},
            {'agy_auth': {'available': False, 'source_version': CANDIDATE_161_VERSION, 'sha256': ''}},
            {'agy_native_161_candidate': None},
            {'agy_auth': legacy_1520},
            {'agy_native_candidate': legacy_1520},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                payload = {**self.manifest, **changes}
                self.input.write_text(json.dumps(payload))
                with patch.object(manage, 'command') as command:
                    with self.assertRaisesRegex(ValueError, 'AGY|1.6.1'):
                        manage.publish(self.input, self.output, self.bundle)
                    command.assert_not_called()
                self.assertFalse(self.output.with_name(self.output.name + '.started').exists())

    def test_declared_agy_image_requires_actual_matching_labels(self) -> None:
        """清单声明可用时，实际镜像标签也须匹配。@return 无。"""
        original = self._image
        def image(role):
            """只改变合成账号镜像的固定摘要。@param role 角色。@return 镜像元数据。"""
            value = original(role)
            if role == 'account':
                value['Config']['Labels']['vibebench.agy-runtime-source-sha256'] = '0' * 64
            return value
        with patch.object(self, '_image', side_effect=image):
            with self.assertRaisesRegex(ValueError, 'AGY'):
                self._publish()

    def test_flower2api_manual_publication_uses_new_package_names(self) -> None:
        """融合分支手动发布生成新包名并保持实际镜像配置身份。@return None。"""
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/flower2api",
                "GITHUB_WORKFLOW_REF": "SilentFlower/vibecoding-bench/.github/workflows/v3-release.yml@refs/heads/flower2api"}):
            result = self._publish()
        self.assertTrue(all('/flower2api-' in entry['reference'] for entry in result['images'].values()))

    def test_two_pushes_and_bundle_reach_the_same_barrier(self) -> None:
        """两路推送与归档必须同时进入屏障，串行交付会超时失败。:return: None。"""
        barrier = threading.Barrier(3, timeout=3)
        original = manage.save_image_bundle
        def save(references, path):
            barrier.wait()
            return original(references, path)
        def command(*args, **kwargs):
            if args[:2] == ('docker', 'push'):
                barrier.wait()
            return self._command(*args, **kwargs)
        with patch.object(manage, 'save_image_bundle', side_effect=save):
            result = self._publish(command)
        self.assertEqual({'control', 'account'}, set(result['images']))
        self.assertTrue(self.bundle.exists())

    def test_automatic_or_unconfirmed_publication_refuses_before_docker(self) -> None:
        """构建及其它入口在 Docker 副作用前拒绝发布。@return None。"""
        cases = [{'GITHUB_EVENT_NAME': event} for event in ('push', 'pull_request', 'workflow_run', '')]
        cases += [{'V3_PUBLISH_CONFIRMED': 'false'}, {'V3_PUBLISH_CONFIRMED': ''},
            {'GITHUB_WORKFLOW_REF': 'SilentFlower/vibecoding-bench/.github/workflows/v3-build.yml@refs/heads/v3'},
            {'GITHUB_SHA': 'invalid'}, {'GITHUB_RUN_ID': '0'}]
        for changes in cases:
            with self.subTest(changes=changes), patch.dict(os.environ, changes), patch.object(manage, 'command') as command:
                with self.assertRaises(ValueError):
                    manage.publish(self.input, self.output, self.bundle)
                command.assert_not_called()
                self.assertFalse(self.output.with_name(self.output.name + '.started').exists())

    def test_push_failure_retains_marker_and_refuses_same_attempt(self) -> None:
        """任一推送在重试耗尽后仍失败均无完整清单；同次重试不能覆盖部分发布。

        :return: None
        """
        for failed_role in ("control", "account"):
            with self.subTest(role=failed_role):
                started = self.output.with_name(self.output.name + ".started")
                started.unlink(missing_ok=True)
                attempts = []

                def fail(*args, **kwargs):
                    """只拒绝指定推送，模拟第一件或第二件持续失败。"""
                    if args[:2] == ("docker", "push") and failed_role in args[2]:
                        attempts.append(args[2])
                        raise subprocess.CalledProcessError(1, args)
                    return self._command(*args, **kwargs)

                with patch.object(manage.time, "sleep") as sleep_mock:
                    with self.assertRaises(subprocess.CalledProcessError):
                        self._publish(fail)
                self.assertEqual(len(attempts), manage.PUSH_RETRY_ATTEMPTS)
                self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], list(manage.PUSH_RETRY_DELAYS))
                self.assertFalse(self.output.exists())
                self.assertFalse(self.bundle.exists())
                self.assertTrue(started.exists())
                with patch.object(manage, "command") as command:
                    with self.assertRaisesRegex(ValueError, "attempt"):
                        manage.publish(self.input, self.output, self.bundle)
                    command.assert_not_called()

    def test_push_retries_transient_failure_and_recovers_digest(self) -> None:
        """docker push 遇 GHCR 瞬态失败时按退避幂等重试并在成功后校验真实仓库摘要。

        :return: None
        """
        account_pushes = []

        def flaky(*args, **kwargs):
            """模拟 account 镜像前两次推送遇瞬态错误、第三次成功。"""
            if args[:2] == ("docker", "push") and "account" in args[2]:
                account_pushes.append(args[2])
                if len(account_pushes) <= 2:
                    raise subprocess.CalledProcessError(1, args)
            return self._command(*args, **kwargs)

        with patch.object(manage.time, "sleep") as sleep_mock:
            result = self._publish(flaky)
        self.assertEqual(len(account_pushes), 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [3, 6])
        self.assertEqual(result["images"]["account"]["registry_digest"], "sha256:" + "4" * 64)
        self.assertTrue(self.output.exists())
        self.assertTrue(self.bundle.exists())

    def test_dirty_wrong_ref_or_reused_output_refuses_before_docker(self) -> None:
        """来源、权限范围与输出边界不符时不产生外部写入。

        :return: None
        """
        for changes in ({"GITHUB_REF": "refs/heads/main"}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_REPOSITORY": "other/repo"}):
            with patch.dict(os.environ, changes), patch.object(manage, "command") as command:
                with self.assertRaises(ValueError):
                    manage.publish(self.input, self.output, self.bundle)
                command.assert_not_called()
        self.manifest["dirty_worktree"] = True
        self.input.write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError, "未提交"):
            manage.publish(self.input, self.output, self.bundle)
        self.manifest["dirty_worktree"] = False
        self.input.write_text(json.dumps(self.manifest))
        self.output.write_bytes(b"existing release")
        with self.assertRaisesRegex(ValueError, "全新"):
            manage.publish(self.input, self.output, self.bundle)
        self.assertEqual(self.output.read_bytes(), b"existing release")

    def test_missing_registry_digest_cannot_produce_delivery_manifest(self) -> None:
        """docker push 返回成功但无可回查 digest 时仍然不能交付。

        :return: None
        """
        def missing(*args, **kwargs):
            """只让正式引用缺少仓库 digest，构建镜像本身仍合法。"""
            if args[:3] == ("docker", "image", "inspect") and args[3].startswith("ghcr.io"):
                image = self._image("control")
                image["RepoDigests"] = []
                return json.dumps([image])
            return self._command(*args, **kwargs)

        with self.assertRaisesRegex(ValueError, "digest"):
            self._publish(missing)
        self.assertFalse(self.output.exists())

    def test_pull_uses_registry_digest_and_rejects_wrong_config_before_tag(self) -> None:
        """远程按固定 digest 拉取，不能把配置 ID 当仓库 digest。

        :return: None
        """
        published = self._publish()
        local = SimpleNamespace(returncode=1, stdout="[]", stderr="No such image")
        with patch.object(manage, "command", side_effect=self._command) as command, patch.object(manage.subprocess, "run", return_value=local):
            manage.pull(self.output)
        pulls = [call.args[2] for call in command.call_args_list if call.args[:2] == ("docker", "pull")]
        self.assertEqual(len(pulls), 2)
        for role, pinned in zip(("control", "account"), pulls):
            entry = published["images"][role]
            self.assertTrue(pinned.endswith("@" + entry["registry_digest"]))

        def wrong(*args, **kwargs):
            """模拟仓库 digest 返回了与清单不符的配置。"""
            if args[:3] == ("docker", "image", "inspect"):
                return '[{"Id":"sha256:wrong"}]'
            return ""

        with patch.object(manage, "command", side_effect=wrong) as command, patch.object(manage.subprocess, "run", return_value=local):
            with self.assertRaisesRegex(ValueError, "配置 ID"):
                manage.pull(self.output)
            self.assertFalse(any(call.args[:2] == ("docker", "tag") for call in command.call_args_list))

    def test_offline_checksum_and_foreign_reference_refuse_before_load(self) -> None:
        """镜像包篡改或指向旧镜像的清单都不能触发 docker load。

        :return: None
        """
        result = self._publish()
        self.bundle.write_bytes(self.bundle.read_bytes() + b"changed")
        with patch.object(manage, "command") as command:
            with self.assertRaisesRegex(ValueError, "SHA256"):
                manage.load_bundle(self.output, self.bundle)
            command.assert_not_called()
        result["images"]["control"]["reference"] = "postgres:latest"
        self.output.write_text(json.dumps(result))
        with patch.object(manage, "command") as command:
            with self.assertRaisesRegex(ValueError, "v3 角色"):
                manage.load_bundle(self.output, self.bundle)
            command.assert_not_called()

    def test_existing_local_tag_cannot_be_overwritten_during_pull(self) -> None:
        """已存在的本地同批标签若内容不同，下载之前就拒绝。

        :return: None
        """
        self._publish()
        existing = SimpleNamespace(returncode=0, stdout='[{"Id":"sha256:foreign"}]', stderr="")
        with patch.object(manage.subprocess, "run", return_value=existing), patch.object(manage, "command") as command:
            with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                manage.pull(self.output)
            command.assert_not_called()

    def test_classic_and_containerd_ids_match_the_same_published_image(self) -> None:
        """不同存储实现的 ID 可不同，仍需匹配同一配置或已发布的 OCI 根。

        :return: None
        """
        published = self._publish()
        entry = published["images"]["control"]
        self.assertTrue(manage._image_matches({"Id": entry["config_digest"]}, entry))
        self.assertTrue(manage._image_matches({"Id": entry["registry_digest"]}, entry))
        self.assertFalse(manage._image_matches({"Id": "sha256:" + "9" * 64}, entry))

    def test_containerd_archive_manifest_uses_original_config_digest(self) -> None:
        """containerd 重建 archive manifest 后仍以原始 config 严格确认内容。

        :return: None
        """
        published = self._publish()
        entry = published["images"]["control"]
        transformed = {"Id": "sha256:" + "9" * 64, "Descriptor": {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": "sha256:" + "9" * 64,
        }}
        with patch.object(manage, "_image_config_digest", return_value=entry["config_digest"]) as digest:
            self.assertTrue(manage._local_image_matches(entry["reference"], transformed, entry))
        digest.assert_called_once_with(entry["reference"])
        with patch.object(manage, "_image_config_digest", return_value="sha256:" + "8" * 64):
            self.assertFalse(manage._local_image_matches(entry["reference"], transformed, entry))
        self.assertFalse(manage._local_image_matches(entry["reference"], {
            "Id": transformed["Id"],
            "Descriptor": {"mediaType": "application/vnd.oci.image.index.v1+json"},
        }, entry))
        self.assertTrue(manage._container_image_matches(transformed["Id"], transformed["Id"], entry))
        self.assertFalse(manage._container_image_matches("sha256:" + "7" * 64, transformed["Id"], entry))


if __name__ == "__main__":
    unittest.main()
