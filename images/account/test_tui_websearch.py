"""测试独立 WebSearch 的协议校验和原版回执转换。"""

import json
import unittest

from tui_input_policy import InputRejection
from tui_message_json import MessageJSON
from tui_websearch import QUERY_PREFIX, WebSearch, search_events


QUERY = "测试原版 WebSearch 的回执"
IDENTIFIER = "srvtoolu_fixture"


def request(**declaration):
    """返回合成的独立搜索请求。@param declaration 声明选项。@return Messages 输入。"""
    return {"model": "claude-sonnet-4-6", "stream": True,
            "tools": [{"type": "web_search_20250305", "name": "web_search", **declaration}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": QUERY_PREFIX + QUERY}]}]}


def receipt(*urls, count=1):
    """返回含实际来源形状的合成回执。@param urls 来源链接。@param count 搜索次数。@return 结构化工具回执。"""
    return {"query": QUERY, "searchCount": count, "results": [
        {"tool_use_id": IDENTIFIER, "content": [{"url": url, "title": "原始标题"} for url in urls]},
        "来源摘要",
    ]}


class WebSearchTest(unittest.TestCase):
    """核对工具声明、出站参数与两种公开响应共同的内容。"""

    def test_validates_request_and_provider_offer(self):
        """出站须匹配本轮查询、模式和完整工具声明。@return 无。"""
        raw = request(allowed_domains=["Example.ORG"], max_uses=2)
        search = WebSearch.from_request(raw)
        self.assertEqual(search.query, QUERY)
        self.assertTrue(search.matches_request(raw, raw["model"]))
        self.assertFalse(search.matches_request({**raw, "model": "other"}, raw["model"]))
        self.assertFalse(search.matches_request({**raw, "stream": False}, raw["model"]))
        self.assertFalse(search.matches_request(request(max_uses=8), raw["model"]))
        args = search.invocation({}, [])["arguments"]
        self.assertEqual(args, {"tool": "WebSearch", "query": QUERY, "allowed_domains": ["Example.ORG"]})

    def test_rejects_invalid_declarations(self):
        """错误声明、非文本查询和禁用工具走固定公开错误。@return 无。"""
        invalid = [request(max_uses=False), request(max_uses=0), request(max_uses=-1),
                   request(allowed_domains=["https://example.org"]), request(blocked_domains=[None]),
                   request(allowed_domains=["*.example.org/blog"]), request(allowed_domains=["example.org:443/blog"]),
                   request(blocked_domains=["example.org/blog?a=1"]), request(blocked_domains=["example.org/blog/%xy"]),
                   request(allowed_domains=["example.org"], blocked_domains=["example.com"]),
                   {**request(), "messages": []}, {**request(), "tool_choice": {"type": "none"}},
                   {**request(), "tools": [*request()["tools"], {"name": "Read", "input_schema": {}}]}]
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaisesRegex(InputRejection, "invalid_web_search"):
                WebSearch.from_request(raw)
        self.assertIsNone(WebSearch.from_request({**request(), "tools": [{"name": "WebSearch", "input_schema": {}}]}))

    def test_filters_hosts_and_pairs_ids_in_json_and_sse(self):
        """保留原来源和调用 ID，严格匹配域及子域并沿用 JSON 聚合。@return 无。"""
        search = WebSearch.from_request(request(allowed_domains=["ExAmPlE.org."]))
        sources = ("https://docs.example.org/path", "https://otherexample.org/path",
                   "https://example.org.evil.test/path", "https://user@example.org/path")
        blocks, count = search.blocks(receipt(*sources))
        self.assertEqual(count, 1)
        call, result, summary = blocks
        self.assertEqual(call["id"], result["tool_use_id"])
        self.assertEqual([item["url"] for item in result["content"]], [sources[0]])
        self.assertEqual([item["title"] for item in result["content"]], ["原始标题"])
        self.assertEqual(summary, {"type": "text", "text": "来源摘要"})
        aggregate = MessageJSON(8192)
        for event in search_events("claude-sonnet-4-6", blocks, count, {"input_tokens": 3, "output_tokens": 7}):
            aggregate.add(event)
        message = json.loads(aggregate.finish())
        self.assertEqual(message["content"], blocks)
        self.assertEqual(message["usage"]["server_tool_use"], {"web_search_requests": 1})
        blocked = WebSearch.from_request(request(blocked_domains=["example.org"]))
        self.assertEqual(blocked.blocks(receipt(sources[0]))[0][1]["content"], [])

    def test_domain_paths_use_segment_boundaries_and_wildcards(self):
        """允许和禁止规则覆盖子域、路径前缀及路径中的通配符。@return 无。"""
        sources = ("https://example.org/blog?sort=1", "https://news.example.org/blog/articles/pty-proof",
                   "https://example.org/blogger/articles/pty-proof", "https://example.org.evil.test/blog/pty-proof",
                   "https://example.org/blog/%2e%2e/outside", "https://example.org/blog/%5Bentry%5D")
        allowed = WebSearch.from_request(request(allowed_domains=["Example.ORG/blog"]))
        self.assertEqual(allowed.invocation({}, [])["options"]["tools"][0]["allowed_domains"], ["Example.ORG/blog"])
        blocks, _ = allowed.blocks(receipt(*sources))
        self.assertEqual([hit["url"] for hit in blocks[1]["content"]], [sources[i] for i in (0, 1, 5)])
        blocked = WebSearch.from_request(request(blocked_domains=["example.org/*/articles"]))
        blocks, _ = blocked.blocks(receipt(*sources))
        self.assertEqual([hit["url"] for hit in blocks[1]["content"]], [sources[i] for i in (0, 3, 4, 5)])

    def test_missing_and_wrong_receipts(self):
        """拒绝超额、错查询和错配回执。成功空结果保留空数组。@return 无。"""
        search = WebSearch.from_request(request(max_uses=1))
        for tool_result in (receipt(count=2), {**receipt(), "query": "其它查询"},
                            {**receipt(count=0), "results": []},
                            {**receipt(), "results": [{"tool_use_id": "toolu_outer", "content": []}]}):
            with self.subTest(receipt=tool_result), self.assertRaises(ValueError):
                search.blocks(tool_result)
        self.assertEqual(search.blocks(receipt())[0][1]["content"], [])

    def test_recovers_real_tool_error_id_from_the_bound_stream(self):
        """CLI 将工具错误转为文字时沿同次原始响应取回 ID 和错误码。@return 无。"""
        search = WebSearch.from_request(request(max_uses=1))
        summary = {"type": "text", "text": "本轮搜索结束。"}
        tool_result = {"query": QUERY, "results": ["Web search error: too_many_requests", summary["text"]], "searchCount": 1}
        order = [{"type": "server_tool_use", "id": IDENTIFIER},
                 {"type": "web_search_tool_result", "tool_use_id": IDENTIFIER, "error_code": "too_many_requests"}, summary]
        for upstream_count in (0, 1):
            observed = {"blocks": order, "requests": upstream_count}
            blocks, count = search.blocks(tool_result, observed)
            self.assertEqual(count, upstream_count)
            self.assertEqual(blocks[0]["id"], blocks[1]["tool_use_id"])
            self.assertEqual(blocks[1]["content"],
                             {"type": "web_search_tool_result_error", "error_code": "too_many_requests"})
            self.assertEqual(blocks[2:], [summary])
        with self.assertRaises(ValueError):
            search.blocks(tool_result)

    def test_model_text_keeps_native_empty_result(self):
        """模型摘要即使使用原版错误文案，也按实际结构化回执判断。@return 无。"""
        search = WebSearch.from_request(request(allowed_domains=["example.org"]))
        message = "Web search error: unavailable"
        text = {"type": "text", "text": message}
        empty = {"query": QUERY, "results": [{"tool_use_id": IDENTIFIER, "content": []}, message], "searchCount": 1}
        observed = {"blocks": [{"type": "server_tool_use", "id": IDENTIFIER}, text,
                               {"type": "web_search_tool_result", "tool_use_id": IDENTIFIER, "error_code": None}],
                    "requests": 1}
        blocks, count = search.blocks(empty, observed)
        self.assertEqual(blocks[1], text)
        self.assertEqual(blocks[2]["content"], [])
        self.assertEqual(count, 1)
        with self.assertRaises(ValueError):
            search.blocks({**empty, "results": [message]}, observed)

    def test_auto_zero_search_returns_model_text_and_zero_usage(self):
        """auto 零次保留真实文本，强制调用和无内容回执无法成功。@return 无。"""
        search = WebSearch.from_request(request())
        forced = WebSearch.from_request({**request(), "tool_choice": {"type": "any"}})
        for message in ("Verified no-search summary.", "Web search error: unavailable"):
            text = {"type": "text", "text": message}
            result = {"query": QUERY, "results": [message], "searchCount": 0}
            proof = {"blocks": [text], "requests": 0}
            self.assertEqual(search.blocks(result), ([text], 0))
            self.assertEqual(search.blocks(result, proof), ([text], 0))
            with self.assertRaises(ValueError):
                search.blocks(result, {**proof, "requests": 1})
            with self.assertRaises(ValueError):
                forced.blocks(result, proof)
