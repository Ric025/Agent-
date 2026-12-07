"""新内核（LangChain / LangGraph）上的两种模式和资料工具（docs/两种模式.md）；以及 kb.engine=langchain 的向量库。
没装对应的包时跳过。依赖的接口和假设见 docs/内核迁移说明.md 第 11 节。"""
from __future__ import annotations
import json, os, sqlite3, subprocess, sys, unittest

from helpers import Case, HAS_LG, LG_SKIP
from fake_openai import FakeEmbedding
from agent import kb as kbm, modes
from agent.kb import retrieve, vectors

HAS_LC_KB = vectors.has_langchain()


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


def _lib(e, files):
    d = os.path.join(e.tmp, "SOP")
    os.makedirs(d, exist_ok=True)
    for rel, text in files.items():
        with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
            f.write(text)
    lib = kbm.create_library(e.rt.store, "公司 SOP")
    kbm.add_source(e.rt.store, lib["id"], d)
    e.rt.kb.indexer.enqueue(lib["id"])
    assert e.rt.kb.indexer.wait_idle(20)
    return lib


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGModes(Case):
    def test_hspace_prompt_hits_and_keep_two(self):
        seen = []

        def last(m, t):
            seen.append(m)
            return {"content": "住宿标准见 [1]"}
        qs = ["住宿标准", "报销时限", "交通标准", "会议纪要"]
        e = self.lg_env([call("kb_search", {"query": q}) for q in qs] + [last])
        _lib(e, {"a.txt": "住宿标准：总监每晚 800 元。", "b.txt": "报销时限：三十天内。", "c.txt": "交通标准：经济舱。",
                 "d.txt": "会议纪要三天内发出。"})
        sid = e.rt.store.add_session(e.ws["id"], mode="hspace")["id"]
        e.rt.send_message(sid, "查一下")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        sysmsg = json.dumps(seen[-1][0], ensure_ascii=False)
        self.assertIn("你在 Hspace 里", sysmsg)
        res = e.results(sid)
        self.assertTrue(all(r.get("hits") for r in res))
        self.assertEqual(res[0]["display"]["kind"], "kb")
        full = [m for m in seen[-1] if m.get("role") == "tool" and retrieve.BEGIN in (m.get("content") or "")]
        self.assertEqual(len(full), 2)

    def test_read_only(self):
        e = self.lg_env([call("write_file", {"path": "SOP/a.txt", "content": "x"}), {"content": "好"}])
        d = os.path.join(e.root, "SOP")
        os.makedirs(d)
        with open(os.path.join(d, "a.txt"), "w", encoding="utf-8") as f:
            f.write("原文")
        lib = kbm.create_library(e.rt.store, "库")
        kbm.add_source(e.rt.store, lib["id"], d)
        sid = e.start("改一下")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        r = e.results(sid)[0]
        self.assertFalse(r["ok"])
        self.assertIn("只读", r["content"])


@unittest.skipUnless(HAS_LC_KB, "没有安装 langchain-chroma、langchain-openai、langchain-classic、chromadb")
class LangchainVectors(Case):
    def test_backend_switch_reindexes_untouched_libraries(self):
        fake = FakeEmbedding()
        self.addCleanup(fake.close)
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                e = self.env([], embedding={"engine": "openai", "base_url": fake.base_url, "model": "fake"},
                             kb={"engine": "builtin"})
                libs = []
                for title in ("财务", "运营"):
                    path = e.write(title + "/政策.txt", title + "的住宿标准")
                    lib = kbm.create_library(e.rt.store, title)
                    kbm.add_source(e.rt.store, lib["id"], path)
                    libs.append(lib["id"])
                    e.rt.kb.indexer.enqueue(lib["id"])
                    self.assertTrue(e.rt.kb.indexer.wait_idle(20))
                for engine in ("auto", "builtin"):
                    if legacy:
                        e.rt.store.x("DELETE FROM meta WHERE key='kb_vec_engine'")
                    e.cfg.update({"kb": {"engine": engine}})
                    # 只要求同步第一个库，第二个库的文件从未改动。
                    e.rt.kb.indexer.enqueue(libs[0])
                    self.assertTrue(e.rt.kb.indexer.wait_idle(20))
                    vs = e.rt.kb.vectors()
                    self.assertEqual(vs.name, "langchain" if engine == "auto" else "builtin")
                    for lid in libs:
                        parts = e.rt.store.q("SELECT id FROM kb_parts WHERE library_id=?", (lid,))
                        self.assertEqual(len(parts), 1)
                        self.assertEqual([hit[0] for hit in vs.query("住宿标准", 3, [lid])], [parts[0]["id"]])

    def test_changing_dimensions_rebuilds_chroma_with_new_embeddings(self):
        fake = FakeEmbedding()
        self.addCleanup(fake.close)
        e = self.env([], embedding={"engine": "openai", "base_url": fake.base_url, "model": "fake"},
                     kb={"engine": "langchain"})
        lib = _lib(e, {"标准.txt": "出差住宿标准。"})
        e.cfg.update({"embedding": {"dims": 64}})
        e.rt.kb.indexer.enqueue(lib["id"])
        self.assertTrue(e.rt.kb.indexer.wait_idle(20))
        got = e.rt.kb.vectors().db().get(include=["embeddings"])["embeddings"]
        self.assertEqual([len(v) for v in got], [64])

    def test_reopen_legacy_collection_without_reembedding(self):
        e = self.env([], kb={"engine": "langchain"})
        directory = os.path.join(e.home, "chroma")
        # 当前 Chroma 不再允许创建两字母的名字；在关闭的临时库里恢复旧版元数据。
        seed = ("import chromadb, sys; c = chromadb.PersistentClient(path=sys.argv[1]); "
                "v = c.create_collection('legacy-seed', embedding_function=None); "
                "v.add(ids=['42'], documents=['已有原文'], embeddings=[[1.0, 0.0]], "
                "metadatas=[{'part_id': 42, 'library_id': 'old', 'doc_id': 'doc'}])")
        subprocess.run([sys.executable, "-c", seed, directory], check=True, timeout=30)
        with sqlite3.connect(os.path.join(directory, "chroma.sqlite3")) as db:
            db.execute("UPDATE collections SET name='kb' WHERE name='legacy-seed'")
        for _ in range(2):
            stored = e.rt.kb.vectors().db().get(ids=["42"], include=["documents", "embeddings"])
            self.assertEqual(stored["documents"], ["已有原文"])
            self.assertEqual(list(stored["embeddings"][0]), [1.0, 0.0])
            e.restart()

    def test_add_query_delete(self):
        fake = FakeEmbedding()
        try:
            e = self.env([], embedding={"engine": "openai", "base_url": fake.base_url, "model": "fake"}, kb={"engine": "langchain"})
            self.assertEqual(e.rt.kb.vectors().name, "langchain")
            lib = _lib(e, {"住宿.txt": "出差住宿：总监级每晚不超过 800 元。", "会议.txt": "会议纪要要在三天内发出。"})
            n = e.rt.store.one("SELECT COUNT(*) AS n FROM kb_vectors")["n"]
            self.assertEqual(n, e.rt.store.one("SELECT COUNT(*) AS n FROM kb_parts")["n"])
            got = e.rt.kb.vectors().query("住宿多少钱", 5, [lib["id"]])
            top = e.rt.store.one("SELECT d.title FROM kb_parts p JOIN kb_docs d ON d.id=p.doc_id WHERE p.id=?", (got[0][0],))
            self.assertEqual(top["title"], "住宿.txt")
            self.assertTrue(any(x.startswith("Instruct:") for x in fake.inputs()))      # 问题加了前缀
            docs = [r["id"] for r in e.rt.store.q("SELECT id FROM kb_docs")]
            e.rt.kb.vectors().delete_docs(docs)
            self.assertEqual(e.rt.kb.vectors().query("住宿多少钱", 5, [lib["id"]]), [])
        finally:
            fake.close()


if __name__ == "__main__":
    unittest.main()
