#!/usr/bin/env python3
"""Lightweight academic-PDF translator and review-layout fallback.

The default overlay mode writes translated prose in the source text regions
without rasterizing or redacting the source page. For strict original-layout
work, prefer ``translate_inplace_babeldoc.py``; facing and bilingual modes are
review aids.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import hashlib
import html
import json
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import numpy as np
import pymupdf


DEFAULT_MODEL = "facebook/nllb-200-distilled-600M"
CACHE_VERSION = 2
WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+(?:[-'][A-Za-zÀ-ÖØ-öø-ÿ]+)*")
URL_OR_EMAIL = re.compile(r"https?://\S+|www\.\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
NUMERIC_CITATION = re.compile(r"\[(?:\s*\d+[a-z]?(?:\s*[-,;]\s*\d+[a-z]?)*\s*)\]")
_CITATION_AUTHOR = r"[A-Z][A-Za-z'’.-]+(?:\s+(?:et al\.|(?:&|and)\s+[A-Z][A-Za-z'’.-]+))?"
_CITATION_ENTRY = rf"{_CITATION_AUTHOR},?\s+(?:19|20)\d{{2}}[a-z]?"
AUTHOR_YEAR_CITATION = re.compile(rf"\((?:{_CITATION_ENTRY})(?:\s*;\s*{_CITATION_ENTRY})*\)")
UPPER_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9-]{1,15}(?![A-Za-z0-9_])")
ACRONYM_DEFINITION = re.compile(
    r"\b([A-Za-z][A-Za-z-]*(?:\s+[A-Za-z][A-Za-z-]*){1,8})\s*\(([A-Z][A-Z0-9-]{1,12})\)"
)
TARGET_SHORT_NAMES = {
    "zho_Hans": "zh",
    "zho_Hant": "zh-Hant",
    "eng_Latn": "en",
    "fra_Latn": "fr",
    "deu_Latn": "de",
    "spa_Latn": "es",
    "jpn_Jpan": "ja",
    "kor_Hang": "ko",
}
ZH_HEADINGS = {
    "abstract": "摘要",
    "keywords": "关键词",
    "introduction": "引言",
    "background": "背景",
    "method": "方法",
    "methods": "方法",
    "experiment": "实验",
    "experiments": "实验",
    "result": "结果",
    "results": "结果",
    "discussion": "讨论",
    "conclusion": "结论",
    "conclusions": "结论",
    "limitations": "局限性",
    "appendix": "附录",
    "references": "参考文献",
    "acknowledgments": "致谢",
    "acknowledgements": "致谢",
    "related work": "相关工作",
    "broader impact": "更广泛影响",
}
DEFAULT_ZH_GLOSSARY = {
    "keywords": "关键词",
    "stochastic magnetic tunnel junction": "随机磁隧道结",
    "magnetic tunnel junction": "磁隧道结",
    "variational autoencoder": "变分自动编码器",
    "recurrent neural network": "循环神经网络",
    "recurrent state space model": "循环状态空间模型",
    "latent state space model": "潜在状态空间模型",
    "state space model": "状态空间模型",
    "latent dynamics model": "潜在动力学模型",
    "deterministic state model": "确定性状态模型",
    "stochastic state model": "随机状态模型",
    "stochastic variables": "随机变量",
    "deterministic variables": "确定性变量",
    "circles represent stochastic variables and squares deterministic variables":
        "圆形节点表示随机变量，方形节点表示确定性变量",
    "self-supervised learning": "自监督学习",
    "reinforcement learning": "强化学习",
    "model predictive control": "模型预测控制",
    "partially observable Markov decision process": "部分可观测马尔可夫决策过程",
    "Markov decision process": "马尔可夫决策过程",
    "Monte Carlo tree search": "蒙特卡洛树搜索",
    "joint-embedding predictive architecture": "联合嵌入预测架构",
    "diffusion policy": "扩散策略",
    "action diffusion": "动作扩散",
    "visuomotor policy": "视觉运动策略",
    "diffusion model": "扩散模型",
    "in-memory computing": "存内计算",
    "probabilistic computing": "概率计算",
    "probabilistic bit": "概率比特",
    "circular in-plane magnets": "圆形面内磁体",
    "circular in-plane magnet": "圆形面内磁体",
    "perpendicular magnets": "垂直磁体",
    "perpendicular magnet": "垂直磁体",
    "low-barrier magnets": "低势垒磁体",
    "low-barrier magnet": "低势垒磁体",
    "free layer": "自由层",
    "reference layer": "参考层",
    "world model": "世界模型",
    "latent space": "潜空间",
}
ZH_POST_REPLACEMENTS = {
    "世界模特": "世界模型",
    "世界榜样": "世界模型",
    "代理商": "智能体",
    "代理人": "智能体",
    "复发神经网络": "循环神经网络",
    "变量自动编码器": "变分自动编码器",
    "高西": "高斯",
    "政策": "策略",
}
FORBIDDEN_ZH_TRANSLATIONS = {
    "复制国家空间模型": "循环状态空间模型",
    "复制状态空间模型": "循环状态空间模型",
    "复发状态空间模型": "循环状态空间模型",
    "可循环状态空间模型": "循环状态空间模型",
    "国家空间模型": "状态空间模型",
    "平方定数变量": "确定性变量",
    "圆体": "按语境使用“圆形节点”或“圆形磁体”",
}


@dataclass
class Line:
    rect: pymupdf.Rect
    text: str
    font_size: float
    color: int
    bold: bool


@dataclass
class TextBlock:
    page_number: int
    rect: pymupdf.Rect
    source: str
    font_size: float
    color: int
    align: int
    line_count: int
    bold: bool = False
    translated: str = ""
    chunks: list[TranslationChunk] = field(default_factory=list)
    protection_failures: list[str] = field(default_factory=list)
    background: tuple[float, float, float] = (1.0, 1.0, 1.0)


@dataclass(frozen=True)
class ProtectedSpan:
    token: str
    original: str
    replacement: str
    kind: str


@dataclass(frozen=True)
class TranslationChunk:
    text: str
    protected: tuple[ProtectedSpan, ...] = ()
    context: str = ""


class TranslationCache:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.items: dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    item = json.loads(line)
                    self.items[item["key"]] = item["translation"]
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue

    @staticmethod
    def make_key(
        model: str,
        src_lang: str,
        tgt_lang: str,
        text: str,
        quality_fingerprint: str = "",
    ) -> str:
        payload = json.dumps(
            [CACHE_VERSION, model, src_lang, tgt_lang, text, quality_fingerprint],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        return self.items.get(key)

    def put(self, key: str, source: str, translation: str) -> None:
        if key in self.items:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"key": key, "source": source, "translation": translation}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.items[key] = translation


class NLLBTranslator:
    def __init__(
        self,
        model_name: str,
        src_lang: str,
        tgt_lang: str,
        device_name: str,
        batch_size: int,
        cache: TranslationCache,
        quality_fingerprint: str = "",
    ) -> None:
        self.model_name = model_name
        self.src_lang = src_lang
        self.tgt_lang = tgt_lang
        self.batch_size = batch_size
        self.cache = cache
        self.quality_fingerprint = quality_fingerprint
        self.device_name = device_name
        self.device = None
        self.torch = None
        self.tokenizer = None
        self.model = None
        self.forced_bos_token_id = None
        print(f"translator configured device={device_name}, batch_size={batch_size}", flush=True)

    def _ensure_loaded(self) -> None:
        if self.model is not None:
            return
        import torch
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

        self.torch = torch
        self.device = choose_device(self.device_name, torch)
        self.tokenizer = AutoTokenizer.from_pretrained(self.model_name, src_lang=self.src_lang)
        dtype = torch.float16 if self.device.type == "cuda" else torch.float32
        model_args = {"use_safetensors": False} if "nllb" in self.model_name.lower() else {}
        self.model = AutoModelForSeq2SeqLM.from_pretrained(
            self.model_name, torch_dtype=dtype, **model_args
        )
        self.model.to(self.device)
        self.model.eval()
        self.forced_bos_token_id = self.tokenizer.convert_tokens_to_ids(self.tgt_lang)
        if self.forced_bos_token_id in (None, self.tokenizer.unk_token_id):
            raise ValueError(f"Unknown target language token: {self.tgt_lang}")
        print(f"  loaded model on {self.device}", flush=True)

    def translate(self, chunks: list[TranslationChunk]) -> tuple[list[str], int, int]:
        texts = [chunk.text for chunk in chunks]
        keys = [
            self.cache.make_key(
                self.model_name,
                self.src_lang,
                self.tgt_lang,
                chunk.text,
                f"{self.quality_fingerprint}|{chunk.context}",
            )
            for chunk in chunks
        ]
        results: list[str | None] = [self.cache.get(key) for key in keys]
        misses = [index for index, value in enumerate(results) if value is None]
        hits = len(texts) - len(misses)
        if hits:
            print(f"  cache hits: {hits}/{len(texts)}", flush=True)
        if misses:
            self._ensure_loaded()

        completed = 0
        cursor = 0
        while cursor < len(misses):
            indexes = misses[cursor : cursor + self.batch_size]
            batch = [texts[index] for index in indexes]
            assert self.torch is not None
            try:
                decoded = self._translate_batch(batch)
            except self.torch.OutOfMemoryError:
                if self.batch_size == 1:
                    raise
                if self.device.type == "cuda":
                    torch.cuda.empty_cache()
                previous = self.batch_size
                self.batch_size = max(1, self.batch_size // 2)
                print(f"  memory pressure: batch_size {previous} -> {self.batch_size}")
                continue

            for index, translated in zip(indexes, decoded, strict=True):
                if pathological(texts[index], translated) or not placeholders_intact(
                    texts[index], translated
                ):
                    translated = self._retry(texts[index])
                results[index] = translated
                self.cache.put(keys[index], texts[index], translated)
            cursor += len(indexes)
            completed += len(indexes)
            if completed == len(misses) or completed % max(1, self.batch_size * 10) == 0:
                print(f"  translated: {completed}/{len(misses)} uncached chunks", flush=True)

        return [value or "" for value in results], hits, len(misses)

    def _translate_batch(self, batch: list[str]) -> list[str]:
        assert self.torch is not None and self.tokenizer is not None and self.model is not None
        assert self.forced_bos_token_id is not None
        encoded = self.tokenizer(
            batch,
            return_tensors="pt",
            padding=True,
            truncation=True,
            max_length=480,
        ).to(self.device)
        input_tokens = int(encoded["attention_mask"].sum(dim=1).max().item())
        with self.torch.inference_mode():
            generated = self.model.generate(
                **encoded,
                forced_bos_token_id=self.forced_bos_token_id,
                max_new_tokens=min(300, max(36, int(input_tokens * 1.8) + 18)),
                num_beams=1,
                repetition_penalty=1.05,
            )
        return self.tokenizer.batch_decode(generated, skip_special_tokens=True)

    def _retry(self, source: str) -> str:
        assert self.torch is not None and self.tokenizer is not None and self.model is not None
        assert self.forced_bos_token_id is not None
        encoded = self.tokenizer(
            [source], return_tensors="pt", truncation=True, max_length=480
        ).to(self.device)
        input_tokens = int(encoded["attention_mask"].sum().item())
        with self.torch.inference_mode():
            generated = self.model.generate(
                **encoded,
                forced_bos_token_id=self.forced_bos_token_id,
                max_new_tokens=min(180, max(28, int(input_tokens * 1.6) + 14)),
                num_beams=1,
                repetition_penalty=1.15,
                no_repeat_ngram_size=4,
            )
        output = self.tokenizer.batch_decode(generated, skip_special_tokens=True)[0]
        return source if pathological(source, output) else output


class OpenAICompatibleTranslator:
    """Quality-first translator for OpenAI-compatible chat-completions APIs."""

    def __init__(
        self,
        model_name: str,
        src_lang: str,
        tgt_lang: str,
        base_url: str,
        api_key: str,
        cache: TranslationCache,
        quality_fingerprint: str = "",
        timeout: float = 180.0,
        review_pass: bool = True,
    ) -> None:
        if not model_name:
            raise ValueError("LLM translation requires --llm-model or OPENAI_MODEL")
        if not api_key:
            raise ValueError("LLM translation requires an API key")
        self.model_name = model_name
        self.src_lang = src_lang
        self.tgt_lang = tgt_lang
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.cache = cache
        self.quality_fingerprint = quality_fingerprint
        self.timeout = timeout
        self.review_pass = review_pass
        print(
            f"translator configured backend=openai-compatible, model={model_name}, "
            f"review_pass={review_pass}",
            flush=True,
        )

    def translate(self, chunks: list[TranslationChunk]) -> tuple[list[str], int, int]:
        keys = [
            self.cache.make_key(
                f"openai-compatible:{self.model_name}",
                self.src_lang,
                self.tgt_lang,
                chunk.text,
                f"{self.quality_fingerprint}|{chunk.context}|{self.base_url}|review={self.review_pass}",
            )
            for chunk in chunks
        ]
        results: list[str | None] = [self.cache.get(key) for key in keys]
        misses = [index for index, value in enumerate(results) if value is None]
        hits = len(chunks) - len(misses)
        if hits:
            print(f"  cache hits: {hits}/{len(chunks)}", flush=True)

        for completed, index in enumerate(misses, 1):
            chunk = chunks[index]
            translated = self._translate_with_retry(chunk)
            results[index] = translated
            self.cache.put(keys[index], chunk.text, translated)
            if completed == len(misses) or completed % 20 == 0:
                print(f"  translated: {completed}/{len(misses)} uncached chunks", flush=True)
        return [value or "" for value in results], hits, len(misses)

    def _translate_with_retry(self, chunk: TranslationChunk) -> str:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                output = self._request(chunk, strict_retry=attempt > 0)
                if pathological(chunk.text, output):
                    raise RuntimeError("translation output failed length/repetition checks")
                if not placeholders_intact(chunk.text, output):
                    raise RuntimeError("translation output altered a protected placeholder")
                return self._review_with_retry(chunk, output) if self.review_pass else output
            except (OSError, ValueError, KeyError, RuntimeError, urllib.error.URLError) as error:
                last_error = error
                if attempt < 2:
                    time.sleep(2**attempt)
        raise RuntimeError(f"LLM translation failed after 3 attempts: {last_error}")

    def _review_with_retry(self, chunk: TranslationChunk, draft: str) -> str:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                output = self._chat(academic_review_prompt(chunk, draft, attempt > 0))
                if pathological(chunk.text, output):
                    raise RuntimeError("review output failed length/repetition checks")
                if not placeholders_intact(chunk.text, output):
                    raise RuntimeError("review output altered a protected placeholder")
                return output
            except (OSError, ValueError, KeyError, RuntimeError, urllib.error.URLError) as error:
                last_error = error
                if attempt < 2:
                    time.sleep(2**attempt)
        raise RuntimeError(f"LLM review failed after 3 attempts: {last_error}")

    def _request(self, chunk: TranslationChunk, strict_retry: bool) -> str:
        prompt = academic_translation_prompt(
            chunk,
            self.src_lang,
            self.tgt_lang,
            strict_retry,
        )
        return self._chat(prompt)

    def _chat(self, prompt: str) -> str:
        body = json.dumps(
            {
                "model": self.model_name,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a meticulous academic translator and scientific editor. "
                            "Follow terminology and preservation rules exactly."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"translation API returned HTTP {error.code}: {detail}") from error
        return str(payload["choices"][0]["message"]["content"]).strip()


class GoogleTranslator:
    """Keyless Google mobile-web translator compatible with PDFMathTranslate's approach."""

    LANGUAGE_MAP = {
        "eng_Latn": "en",
        "zho_Hans": "zh-CN",
        "zho_Hant": "zh-TW",
        "deu_Latn": "de",
        "fra_Latn": "fr",
        "spa_Latn": "es",
        "jpn_Jpan": "ja",
        "kor_Hang": "ko",
    }

    def __init__(
        self,
        src_lang: str,
        tgt_lang: str,
        cache: TranslationCache,
        quality_fingerprint: str = "",
        timeout: float = 60.0,
        workers: int = 4,
    ) -> None:
        self.src_lang = self.LANGUAGE_MAP.get(src_lang, src_lang)
        self.tgt_lang = self.LANGUAGE_MAP.get(tgt_lang, tgt_lang)
        self.cache = cache
        self.quality_fingerprint = quality_fingerprint
        self.timeout = timeout
        self.workers = max(1, min(8, workers))
        print(
            f"translator configured backend=google, workers={self.workers}",
            flush=True,
        )

    def translate(self, chunks: list[TranslationChunk]) -> tuple[list[str], int, int]:
        keys = [
            self.cache.make_key(
                "google-mobile-web",
                self.src_lang,
                self.tgt_lang,
                chunk.text,
                f"{self.quality_fingerprint}|{chunk.context}",
            )
            for chunk in chunks
        ]
        results: list[str | None] = [self.cache.get(key) for key in keys]
        misses = [index for index, value in enumerate(results) if value is None]
        hits = len(chunks) - len(misses)
        if hits:
            print(f"  cache hits: {hits}/{len(chunks)}", flush=True)

        completed = 0
        for start in range(0, len(misses), self.workers):
            indexes = misses[start : start + self.workers]
            def translate_index(index: int) -> str:
                try:
                    return self._translate_one(chunks[index])
                except Exception as error:
                    preview = chunks[index].text[:220].replace("\n", " ")
                    raise RuntimeError(
                        f"chunk {index} failed ({preview!r}): {error}"
                    ) from error
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(indexes)) as executor:
                translated_batch = list(
                    executor.map(translate_index, indexes)
                )
            for index, translated in zip(indexes, translated_batch, strict=True):
                results[index] = translated
                self.cache.put(keys[index], chunks[index].text, translated)
            completed += len(indexes)
            if completed == len(misses) or completed % 20 == 0:
                print(f"  translated: {completed}/{len(misses)} uncached chunks", flush=True)
        return [value or "" for value in results], hits, len(misses)

    def _translate_one(self, chunk: TranslationChunk) -> str:
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                query = urllib.parse.urlencode(
                    {"sl": self.src_lang, "tl": self.tgt_lang, "q": chunk.text}
                )
                request = urllib.request.Request(
                    f"https://translate.google.com/m?{query}",
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    page = response.read().decode("utf-8", errors="replace")
                match = re.search(r'class="result-container">(.*?)<', page, flags=re.DOTALL)
                if not match:
                    raise RuntimeError("Google translation response did not contain a result")
                output = html.unescape(match.group(1)).strip()
                if pathological(chunk.text, output):
                    raise RuntimeError("Google translation failed length/repetition checks")
                if not placeholders_intact(chunk.text, output):
                    raise RuntimeError("Google translation altered a protected placeholder")
                return output
            except (OSError, RuntimeError, urllib.error.URLError) as error:
                last_error = error
                if attempt < 3:
                    time.sleep(2**attempt)
        raise RuntimeError(f"Google translation failed after 4 attempts: {last_error}")


class BingTranslator:
    """Keyless Bing web translator, following PDFMathTranslate's public backend."""

    LANGUAGE_MAP = {
        "eng_Latn": "en",
        "zho_Hans": "zh-Hans",
        "zho_Hant": "zh-Hant",
        "deu_Latn": "de",
        "fra_Latn": "fr",
        "spa_Latn": "es",
        "jpn_Jpan": "ja",
        "kor_Hang": "ko",
    }
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    )

    def __init__(
        self,
        src_lang: str,
        tgt_lang: str,
        cache: TranslationCache,
        quality_fingerprint: str = "",
        timeout: float = 60.0,
        workers: int = 4,
    ) -> None:
        import requests

        self.requests = requests
        self.src_lang = self.LANGUAGE_MAP.get(src_lang, src_lang)
        self.tgt_lang = self.LANGUAGE_MAP.get(tgt_lang, tgt_lang)
        self.cache = cache
        self.quality_fingerprint = quality_fingerprint
        self.timeout = timeout
        self.workers = max(1, min(8, workers))
        self.local = threading.local()
        print(f"translator configured backend=bing, workers={self.workers}", flush=True)

    def translate(self, chunks: list[TranslationChunk]) -> tuple[list[str], int, int]:
        keys = [
            self.cache.make_key(
                "bing-web",
                self.src_lang,
                self.tgt_lang,
                chunk.text,
                f"{self.quality_fingerprint}|{chunk.context}",
            )
            for chunk in chunks
        ]
        results: list[str | None] = [self.cache.get(key) for key in keys]
        misses = [index for index, value in enumerate(results) if value is None]
        hits = len(chunks) - len(misses)
        if hits:
            print(f"  cache hits: {hits}/{len(chunks)}", flush=True)

        completed = 0
        for start in range(0, len(misses), self.workers):
            indexes = misses[start : start + self.workers]
            def translate_index(index: int) -> str:
                try:
                    return self._translate_one(chunks[index])
                except Exception as error:
                    preview = chunks[index].text[:220].replace("\n", " ")
                    raise RuntimeError(
                        f"chunk {index} failed ({preview!r}): {error}"
                    ) from error
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(indexes)) as executor:
                translated_batch = list(
                    executor.map(translate_index, indexes)
                )
            for index, translated in zip(indexes, translated_batch, strict=True):
                results[index] = translated
                self.cache.put(keys[index], chunks[index].text, translated)
            completed += len(indexes)
            if completed == len(misses) or completed % 20 == 0:
                print(f"  translated: {completed}/{len(misses)} uncached chunks", flush=True)
        return [value or "" for value in results], hits, len(misses)

    def _client(self):
        client = getattr(self.local, "client", None)
        if client is not None:
            return client
        session = self.requests.Session()
        headers = {"User-Agent": self.USER_AGENT}
        response = session.get(
            "https://www.bing.com/translator",
            headers=headers,
            timeout=self.timeout,
        )
        response.raise_for_status()
        ig = re.findall(r'"ig":"(.*?)"', response.text)[0]
        iid = re.findall(r'data-iid="(.*?)"', response.text)[-1]
        key, token = re.findall(
            r'params_AbusePreventionHelper\s*=\s*\[(.*?),"(.*?)",',
            response.text,
        )[0]
        client = (session, response.url[:-10], ig, iid, key, token, headers)
        self.local.client = client
        return client

    def _translate_one(self, chunk: TranslationChunk) -> str:
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                session, url, ig, iid, key, token, headers = self._client()
                request_text = self._shorten_placeholders(chunk.text)
                response = session.post(
                    f"{url}ttranslatev3?IG={ig}&IID={iid}",
                    data={
                        "fromLang": self.src_lang,
                        "to": self.tgt_lang,
                        "text": request_text[:1000],
                        "token": token,
                        "key": key,
                    },
                    headers=headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                output = self._expand_placeholders(
                    str(response.json()[0]["translations"][0]["text"]).strip()
                )
                if pathological(chunk.text, output):
                    raise RuntimeError("Bing translation failed length/repetition checks")
                if not placeholders_intact(chunk.text, output):
                    raise RuntimeError("Bing translation altered a protected placeholder")
                return output
            except (OSError, KeyError, IndexError, RuntimeError, ValueError) as error:
                last_error = error
                self.local.client = None
                if attempt < 3:
                    time.sleep(2**attempt)
            except self.requests.RequestException as error:
                last_error = error
                self.local.client = None
                if attempt < 3:
                    time.sleep(2**attempt)
        raise RuntimeError(f"Bing translation failed after 4 attempts: {last_error}")

    @staticmethod
    def _shorten_placeholders(text: str) -> str:
        abbreviations = {
            "URL": "U",
            "TERM": "T",
            "CITATION": "C",
            "IDENTIFIER": "I",
        }

        def replace(match: re.Match[str]) -> str:
            return "{" + abbreviations[match.group(1).upper()] + str(int(match.group(2))) + "}"

        return re.sub(
            r"ZXQ(URL|TERM|CITATION|IDENTIFIER)(\d{4})QXZ",
            replace,
            text,
            flags=re.IGNORECASE,
        )

    @staticmethod
    def _expand_placeholders(text: str) -> str:
        names = {"U": "URL", "T": "TERM", "C": "CITATION", "I": "IDENTIFIER"}

        def replace(match: re.Match[str]) -> str:
            return make_protected_token(names[match.group(1).upper()], int(match.group(2)))

        return re.sub(
            r"[\{｛]\s*([UTCI])\s*(\d+)\s*[\}｝]",
            replace,
            text,
            flags=re.IGNORECASE,
        )


def academic_translation_prompt(
    chunk: TranslationChunk,
    src_lang: str,
    tgt_lang: str,
    strict_retry: bool = False,
) -> str:
    term_lines = [
        f"- {span.token}: source term {span.original!r}; canonical target {span.replacement!r}"
        for span in chunk.protected
        if span.kind == "term"
    ]
    glossary_block = "\n".join(term_lines) if term_lines else "- none"
    retry_rule = (
        "\nA previous attempt corrupted a protected token. Check every token character-by-character."
        if strict_retry
        else ""
    )
    context = chunk.context or "No additional document context."
    return f"""Translate the SOURCE from {src_lang} to {tgt_lang} as publication-quality academic prose.

Rules:
1. Preserve meaning, logical relations, modality, negation, numbers, citations, variables, units, and acronyms. Do not add or omit claims.
2. Use established domain terminology and natural target-language syntax; do not translate word by word.
3. Copy every ZXQ...QXZ placeholder exactly once and unchanged. A later deterministic pass replaces term placeholders with the canonical targets below.
4. Output only the translation of SOURCE, with no notes or quotation marks.{retry_rule}

Document context (context only; do not include it in the output):
{context}

Protected terminology:
{glossary_block}

SOURCE:
{chunk.text}"""


def academic_review_prompt(
    chunk: TranslationChunk,
    draft: str,
    strict_retry: bool = False,
) -> str:
    term_lines = [
        f"- {span.token}: {span.original!r} -> {span.replacement!r}"
        for span in chunk.protected
        if span.kind == "term"
    ]
    retry_rule = (
        "\nA previous review corrupted a protected token. Verify each ZXQ...QXZ token exactly."
        if strict_retry
        else ""
    )
    return f"""Act as the final bilingual reviewer of an academic translation.

Compare DRAFT against SOURCE and silently correct mistranslations, omissions, added claims, broken logic, inconsistent terminology, literal translation, and unnatural target-language syntax. Preserve numbers, modality, negation, citations, variables, units, acronyms, and every ZXQ...QXZ token exactly once. Output only the corrected translation.{retry_rule}

Document context:
{chunk.context or 'No additional document context.'}

Canonical terminology restored after review:
{chr(10).join(term_lines) if term_lines else '- none'}

SOURCE:
{chunk.text}

DRAFT:
{draft}"""


def choose_device(name: str, torch_module):
    if name != "auto":
        return torch_module.device(name)
    if torch_module.cuda.is_available():
        return torch_module.device("cuda")
    if getattr(torch_module.backends, "mps", None) and torch_module.backends.mps.is_available():
        return torch_module.device("mps")
    return torch_module.device("cpu")


def pathological(source: str, output: str) -> bool:
    compact = re.sub(r"\s+", "", output)
    if not compact or len(compact) > max(160, len(source) * 3):
        return True
    # Opaque placeholders deliberately share a long prefix. Exclude them from
    # repetition detection or terminology-dense paragraphs look pathological.
    repetition_text = re.sub(
        r"ZXQ(?:URL|TERM|CITATION|IDENTIFIER)\d{4}QXZ",
        "",
        compact,
        flags=re.IGNORECASE,
    )
    if len(repetition_text) >= 48:
        grams = [
            repetition_text[index : index + 6]
            for index in range(len(repetition_text) - 5)
        ]
        if grams and max(grams.count(gram) for gram in set(grams)) >= 8:
            return True
    return False


def line_from_dict(raw: dict) -> Line | None:
    spans = raw.get("spans", [])
    text = "".join(span.get("text", "") for span in spans)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    weighted_sizes: list[float] = []
    for span in spans:
        size = float(span.get("size", 9.0))
        weighted_sizes.extend([size] * max(1, min(20, len(span.get("text", "")))))
    size = statistics.median(weighted_sizes) if weighted_sizes else 9.0
    color = int(spans[0].get("color", 0)) if spans else 0
    bold = any(
        bool(int(span.get("flags", 0)) & 16)
        or "bold" in str(span.get("font", "")).lower()
        for span in spans
    )
    return Line(pymupdf.Rect(raw["bbox"]), text, size, color, bold)


def vertical_overlap(a: pymupdf.Rect, b: pymupdf.Rect) -> float:
    intersection = max(0.0, min(a.y1, b.y1) - max(a.y0, b.y0))
    return intersection / max(0.01, min(a.height, b.height))


def union_rect(lines: Iterable[Line]) -> pymupdf.Rect:
    iterator = iter(lines)
    first = next(iterator)
    rect = pymupdf.Rect(first.rect)
    for line in iterator:
        rect.include_rect(line.rect)
    return rect


def split_semantic_lines(raw: dict, page_width: float) -> list[list[Line]]:
    lines = [line_from_dict(item) for item in raw.get("lines", [])]
    lines = [line for line in lines if line is not None]
    if not lines:
        return []
    groups: list[list[Line]] = [[lines[0]]]
    for line in lines[1:]:
        current = groups[-1]
        previous = current[-1]
        current_rect = union_rect(current)
        gap = line.rect.y0 - previous.rect.y1
        size_ratio = line.font_size / max(0.1, previous.font_size)
        same_style = 0.67 <= size_ratio <= 1.50
        same_row = vertical_overlap(previous.rect, line.rect) > 0.30
        indent_close = abs(line.rect.x0 - current_rect.x0) <= max(18.0, page_width * 0.04)
        wide_line = line.rect.width >= page_width * 0.30
        flow_gap = -1.5 <= gap <= max(4.0, 0.85 * max(line.font_size, previous.font_size))
        if not same_row and same_style and flow_gap and (indent_close or wide_line):
            current.append(line)
        else:
            groups.append([line])
    return groups


def group_text(lines: list[Line]) -> str:
    output = lines[0].text
    for line in lines[1:]:
        if output.endswith("-") and line.text[:1].islower():
            output = output[:-1] + line.text
        else:
            output += " " + line.text
    return re.sub(r"\s+", " ", output).strip()


def probable_author_names(text: str, font_size: float) -> bool:
    words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", text)
    if not 2 <= len(words) <= 80 or font_size > 13:
        return False
    titlecase = sum(
        word[:1].isupper() and (len(word) == 1 or word[1:].islower()) for word in words
    )
    prose_markers = re.search(
        r"\b(is|are|was|were|we|our|this|that|using|learn|model|method|result)\b",
        text,
        re.IGNORECASE,
    )
    return titlecase / len(words) >= 0.58 and prose_markers is None


def should_translate(text: str) -> bool:
    without_links = URL_OR_EMAIL.sub("", text)
    words = WORD.findall(without_links)
    if len(words) < 2 or not any(len(word) >= 3 for word in words):
        return False
    visible = sum(not character.isspace() for character in text)
    letters = sum(character.isalpha() for character in text)
    if visible and letters / visible < 0.33:
        return False
    if re.search(r"\barXiv\s*:", text, re.IGNORECASE) and len(words) < 12:
        return False
    return True


def fixed_heading(text: str, target_lang: str) -> str:
    if target_lang != "zho_Hans":
        return ""
    match = re.fullmatch(r"\s*((?:\d+(?:\.\d+)*\.?\s*)?)([A-Za-z][A-Za-z -]+)\s*", text)
    if not match:
        return ""
    translated = ZH_HEADINGS.get(match.group(2).strip().lower(), "")
    return f"{match.group(1)}{translated}" if translated else ""


def overlaps_image(page: pymupdf.Page, rect: pymupdf.Rect) -> bool:
    for image in page.get_image_info():
        image_rect = pymupdf.Rect(image["bbox"])
        intersection = rect & image_rect
        if not intersection.is_empty and intersection.get_area() / max(1.0, rect.get_area()) > 0.05:
            return True
    return False


def split_sentences(text: str, max_words: int = 55) -> list[str]:
    if len(WORD.findall(text)) <= max_words:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(])", text)
    chunks: list[str] = []
    current: list[str] = []
    count = 0
    for sentence in sentences:
        sentence_count = len(WORD.findall(sentence))
        if current and count + sentence_count > max_words:
            chunks.append(" ".join(current))
            current, count = [], 0
        if sentence_count > max_words:
            tokens = sentence.split()
            for start in range(0, len(tokens), max_words):
                if current:
                    chunks.append(" ".join(current))
                    current, count = [], 0
                chunks.append(" ".join(tokens[start : start + max_words]))
        else:
            current.append(sentence)
            count += sentence_count
    if current:
        chunks.append(" ".join(current))
    return chunks


def source_term_pattern(source: str) -> re.Pattern[str]:
    """Match a term across ordinary spaces or common Unicode hyphen variants."""
    parts = [part for part in re.split(r"[\s\-‐‑‒–—]+", source.strip()) if part]
    if not parts:
        return re.compile(r"(?!)")
    last = re.escape(parts[-1])
    if not parts[-1].lower().endswith("s"):
        if parts[-1].lower().endswith("y"):
            last = re.escape(parts[-1][:-1]) + r"(?:y|ies)"
        else:
            last += r"(?:s|es)?"
    body = r"[\s\-‐‑‒–—]+".join([*(re.escape(part) for part in parts[:-1]), last])
    return re.compile(rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])", re.IGNORECASE)


def make_protected_token(kind: str, index: int) -> str:
    return f"ZXQ{kind.upper()}{index:04d}QXZ"


def tolerant_token_pattern(token: str) -> re.Pattern[str]:
    separator = r"[\s\u200b_-]*"
    return re.compile(separator.join(re.escape(character) for character in token), re.IGNORECASE)


def protect_spans(
    text: str,
    glossary: dict[str, str] | None = None,
) -> tuple[str, list[ProtectedSpan]]:
    """Replace immutable spans with opaque tokens and remember exact restorations."""
    values: list[ProtectedSpan] = []

    def protect(match: re.Match[str], kind: str, replacement: str) -> str:
        token = make_protected_token(kind, len(values))
        values.append(ProtectedSpan(token, match.group(0), replacement, kind))
        return f" {token} "

    def protect_identifier(match: re.Match[str]) -> str:
        value = match.group(0)
        if re.fullmatch(r"ZXQ(?:URL|CITATION)\d{4}QXZ", value, flags=re.IGNORECASE):
            return value
        return protect(match, "identifier", value)

    text = URL_OR_EMAIL.sub(lambda match: protect(match, "url", match.group(0)), text)
    text = NUMERIC_CITATION.sub(
        lambda match: protect(match, "citation", match.group(0)), text
    )
    text = AUTHOR_YEAR_CITATION.sub(
        lambda match: protect(match, "citation", match.group(0)), text
    )
    text = UPPER_IDENTIFIER.sub(protect_identifier, text)
    for source in sorted(glossary or {}, key=len, reverse=True):
        target = glossary[source]
        text = source_term_pattern(source).sub(
            lambda match, target=target: protect(match, "term", target),
            text,
        )
    return re.sub(r"\s+", " ", text).strip(), values


def restore_spans(
    text: str,
    values: Iterable[ProtectedSpan],
    failures: list[str] | None = None,
) -> str:
    for span in values:
        pattern = tolerant_token_pattern(span.token)
        text, count = pattern.subn(lambda _: span.replacement, text)
        valid_count = count >= 1 if span.kind == "identifier" else count == 1
        if not valid_count and failures is not None:
            failures.append(f"{span.token}:{span.kind}:occurrences={count}")
    return re.sub(r"\s+([,.;:!?，。；：！？])", r"\1", text).strip()


def placeholders_intact(source: str, output: str) -> bool:
    tokens = re.findall(
        r"ZXQ(?:URL|TERM|CITATION|IDENTIFIER)\d{4}QXZ",
        source,
        flags=re.IGNORECASE,
    )
    for token in tokens:
        count = len(tolerant_token_pattern(token).findall(output))
        if "IDENTIFIER" in token.upper():
            if count < 1:
                return False
        elif count != 1:
            return False
    return True


def polish(text: str, target_lang: str) -> str:
    if target_lang == "zho_Hans":
        for source, target in ZH_POST_REPLACEMENTS.items():
            text = text.replace(source, target)
        text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)
    text = re.sub(
        r"\b([A-Za-z][A-Za-z0-9-]{1,24})\s*[（(]\s*\1\s*[）)]",
        r"\1",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+([，。；：！？])", r"\1", text).strip()


def source_conditioned_polish(text: str, source: str, target_lang: str) -> str:
    """Repair common term choices only when the source licenses the change."""
    text = polish(text, target_lang)
    if target_lang != "zho_Hans":
        return text
    if re.match(r"^\s*Abstract\b", source, re.IGNORECASE):
        text = re.sub(r"^\s*摘要[：:]?\s*", "", text)
        text = re.sub(r"(?:抽象|摘要)(?=规划)", "", text, count=1)
        text = f"摘要\n{text}"
    if re.search(r"\bagents?\b", source, re.IGNORECASE):
        text = text.replace("代理", "智能体")
    if re.search(r"\bplanning\b", source, re.IGNORECASE):
        text = text.replace("计划", "规划")
    if re.search(r"\bplanner\b", source, re.IGNORECASE):
        text = text.replace("规划者", "规划器")
    if re.search(r"\bdynamics?\b", source, re.IGNORECASE):
        for draft, canonical in {
            "环境动态": "环境动力学",
            "学习动态": "学习动力学",
            "学习到的动态": "学习到的动力学",
            "真实动态": "真实动力学",
            "已知动态": "已知动力学",
            "动态模型": "动力学模型",
        }.items():
            text = text.replace(draft, canonical)
    if re.search(r"\bepisodes?\b", source, re.IGNORECASE):
        text = text.replace("情节", "训练回合").replace("剧集", "训练回合")
        text = text.replace("种子事件", "种子训练回合")
    if re.search(r"\bBellman backups?\b", source, re.IGNORECASE):
        text = text.replace("贝尔曼回传", "贝尔曼备份")
    return text


def infer_alignment(rect: pymupdf.Rect, page_width: float, text: str) -> int:
    centered = abs((rect.x0 + rect.x1) / 2 - page_width / 2) < page_width * 0.08
    return pymupdf.TEXT_ALIGN_CENTER if centered and len(text) < 180 else pymupdf.TEXT_ALIGN_LEFT


def find_document_title(doc: pymupdf.Document) -> str:
    if not len(doc):
        return ""
    candidates: list[tuple[float, str]] = []
    page = doc[0]
    for raw in page.get_text("dict", sort=True).get("blocks", []):
        if raw.get("type") != 0:
            continue
        for lines in split_semantic_lines(raw, page.rect.width):
            text = group_text(lines)
            size = statistics.median(line.font_size for line in lines)
            words = WORD.findall(text)
            if (
                3 <= len(words) <= 32
                and not URL_OR_EMAIL.search(text)
                and not probable_author_names(text, size)
            ):
                candidates.append((size, text))
    return max(candidates, default=(0.0, ""), key=lambda item: (item[0], len(item[1])))[1]


def looks_like_section_heading(text: str, font_size: float) -> bool:
    words = WORD.findall(text)
    if not 1 <= len(words) <= 14 or len(text) > 140:
        return False
    numbered = bool(re.match(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Z]\.)\s+", text))
    named = text.strip().lower().rstrip(".") in ZH_HEADINGS
    title_case = sum(word[:1].isupper() for word in words) / len(words) >= 0.65
    return numbered or named or (font_size >= 11.5 and title_case)


def normalized_heading_text(text: str) -> str:
    return re.sub(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Z]\.)\s*", "", text).strip().lower()


def begins_post_reference_material(text: str, font_size: float) -> bool:
    normalized = normalized_heading_text(text)
    return font_size >= 10.5 and (
        bool(re.match(r"^\s*[A-Z]\.\s+[A-Z]", text))
        or normalized.startswith("appendix")
        or normalized.startswith("supplementary")
        or normalized.startswith("additional experiment")
    )


def collect_blocks(
    doc: pymupdf.Document,
    target_lang: str,
    glossary: dict[str, str],
    translate_figure_labels: bool,
    translate_references: bool = False,
) -> tuple[list[TextBlock], list[TranslationChunk]]:
    blocks: list[TextBlock] = []
    chunks: list[TranslationChunk] = []
    document_title = find_document_title(doc)
    section_heading = ""
    in_references = False
    for page_number, page in enumerate(doc, 1):
        for raw in page.get_text("dict", sort=True).get("blocks", []):
            if raw.get("type") != 0:
                continue
            for lines in split_semantic_lines(raw, page.rect.width):
                source = group_text(lines)
                rect = union_rect(lines)
                size = statistics.median(line.font_size for line in lines)
                if in_references and begins_post_reference_material(source, size):
                    in_references = False
                if in_references and not translate_references:
                    continue
                heading = fixed_heading(source, target_lang)
                if looks_like_section_heading(source, size):
                    section_heading = source
                if probable_author_names(source, size):
                    continue
                first_page_footer = (
                    page_number == 1
                    and rect.y0 >= page.rect.height * 0.80
                    and bool(
                        re.search(
                            r"\b(?:Proceedings|Conference|Copyright|Correspondence|Affiliations?)\b",
                            source,
                            re.IGNORECASE,
                        )
                    )
                )
                if first_page_footer:
                    continue
                if not heading and not should_translate(source):
                    continue
                is_caption = bool(re.match(r"\s*(fig(?:ure)?\.?|table|algorithm)\s*\d", source, re.I))
                # Keep only genuinely tiny diagram labels untouched. A broader
                # cutoff also suppresses keywords and the first line of figure
                # captions, which are useful prose and should be translated.
                compact_label = len(source) <= 12 and size <= 9.5 and len(lines) <= 2
                plot_parameter_label = (
                    size <= 9.5
                    and len(lines) <= 2
                    and len(source) <= 90
                    and len(re.findall(r"[A-Za-z][A-Za-z0-9_-]*\s*=", source)) >= 2
                )
                if not translate_figure_labels and not is_caption:
                    if compact_label or plot_parameter_label or overlaps_image(page, rect):
                        continue
                block = TextBlock(
                    page_number=page_number,
                    rect=rect,
                    source=source,
                    font_size=size,
                    color=lines[0].color,
                    align=infer_alignment(rect, page.rect.width, source),
                    line_count=len(lines),
                    bold=any(line.bold for line in lines),
                    translated=heading,
                )
                if not heading:
                    for chunk in split_sentences(source):
                        protected_text, protected = protect_spans(chunk, glossary)
                        context_parts = []
                        if document_title:
                            context_parts.append(f"Paper title: {document_title}")
                        if section_heading:
                            context_parts.append(f"Current section: {section_heading}")
                        unit = TranslationChunk(
                            protected_text,
                            tuple(protected),
                            "\n".join(context_parts),
                        )
                        block.chunks.append(unit)
                        chunks.append(unit)
                blocks.append(block)
                if normalized_heading_text(source).rstrip(".") in {"references", "bibliography"}:
                    in_references = True
    return blocks, chunks


def assign_translations(
    blocks: list[TextBlock], outputs: list[str], target_lang: str
) -> None:
    index = 0
    for block in blocks:
        if block.translated:
            continue
        items = outputs[index : index + len(block.chunks)]
        index += len(block.chunks)
        restored: list[str] = []
        for value, chunk in zip(items, block.chunks, strict=True):
            restored.append(
                source_conditioned_polish(
                    restore_spans(value, chunk.protected, block.protection_failures),
                    chunk.text,
                    target_lang,
                )
            )
        block.translated = " ".join(restored).strip()
    if index != len(outputs):
        raise RuntimeError(f"translation assignment mismatch: used {index}, have {len(outputs)}")


def blocks_in_reading_order(
    blocks: list[TextBlock], page_width: float
) -> list[TextBlock]:
    """Return a stable reading order for common two-column paper layouts.

    PyMuPDF's geometric ``sort=True`` interleaves the left and right columns by
    baseline. Academic prose is normally read down the left column and then the
    right. Centered/full-width titles and captions are placed before or after
    the columns according to their vertical position.
    """
    if not blocks:
        return []
    midpoint = page_width / 2
    wide: list[TextBlock] = []
    left: list[TextBlock] = []
    right: list[TextBlock] = []
    for block in blocks:
        center = (block.rect.x0 + block.rect.x1) / 2
        centered = (
            block.rect.width >= page_width * 0.35
            and block.rect.x0 < midpoint < block.rect.x1
            and abs(center - midpoint) < page_width * 0.14
        )
        if block.rect.width >= page_width * 0.62 or centered:
            wide.append(block)
        elif block.rect.x0 < midpoint:
            left.append(block)
        else:
            right.append(block)
    left.sort(key=lambda item: (item.rect.y0, item.rect.x0))
    right.sort(key=lambda item: (item.rect.y0, item.rect.x0))
    wide.sort(key=lambda item: (item.rect.y0, item.rect.x0))
    body_candidates = [
        item
        for item in blocks
        if len(item.source) >= 100 or item.rect.height >= 24
    ]
    if body_candidates:
        body_top = min(item.rect.y0 for item in body_candidates)
        leading = [
            item
            for item in blocks
            if item.rect.y0 < body_top - 2
            or (item in wide and item.rect.y0 <= body_top + 8)
        ]
    else:
        leading = list(wide)
    leading.sort(key=lambda item: (item.rect.y0, item.rect.x0))
    leading_ids = {id(item) for item in leading}
    left = [item for item in left if id(item) not in leading_ids]
    right = [item for item in right if id(item) not in leading_ids]
    trailing = [item for item in wide if id(item) not in leading_ids]
    return leading + left + right + trailing


def bilingual_block_html(block: TextBlock) -> str:
    translated = html.escape(block.translated).replace("\n", "<br>")
    source = block.source.strip()
    caption = bool(re.match(r"\s*(fig(?:ure)?\.?|table|algorithm)\s*\d", source, re.I))
    heading = looks_like_section_heading(source, block.font_size) or (
        block.bold
        and len(source) <= 120
        and not caption
        and not re.search(r"[=←→]", source)
    )
    if heading:
        return f"<h2>{translated}</h2>"
    if caption:
        return f'<p class="caption">{translated}</p>'
    if block.font_size >= 13:
        return f"<h1>{translated}</h1>"
    return f"<p>{translated}</p>"


def build_bilingual_document(
    source: pymupdf.Document,
    blocks: list[TextBlock],
    source_name: str,
) -> tuple[pymupdf.Document, int, list[float]]:
    """Build an A3 landscape source/translation review PDF.

    The left panel is the original PDF page embedded as vector content. The
    right panel is reflowed searchable text, so dense Chinese no longer has to
    fit the much smaller English block rectangles.
    """
    width, height = 1190.55, 841.89  # ISO A3 landscape, points
    half = width / 2
    output = pymupdf.open()
    by_page: dict[int, list[TextBlock]] = defaultdict(list)
    for block in blocks:
        by_page[block.page_number].append(block)
    fit_failures = 0
    scales: list[float] = []
    css = """
        * { box-sizing: border-box; }
        body { font-family: sans-serif; color: #1d2a33; font-size: 9.3pt; line-height: 1.58; }
        h1 { color: #17324d; font-size: 16pt; line-height: 1.38; margin: 0 0 14pt 0; }
        h2 { color: #17324d; font-size: 11.5pt; line-height: 1.42; margin: 13pt 0 8pt 0; }
        p { margin: 0 0 8pt 0; text-align: justify; }
        .caption { color: #405563; font-size: 8.4pt; line-height: 1.48; margin-bottom: 9pt; }
        .note { color: #667985; font-size: 9pt; }
    """
    for page_index, source_page in enumerate(source):
        page_number = page_index + 1
        page = output.new_page(width=width, height=height)
        page.draw_rect(page.rect, color=None, fill=(0.965, 0.976, 0.984))
        page.draw_rect(pymupdf.Rect(half, 0, width, height), color=None, fill=(1, 1, 1))
        page.draw_line((half, 0), (half, height), color=(0.82, 0.87, 0.90), width=0.8)
        page.insert_text((22, 28), f"SOURCE  {page_number} / {len(source)}", fontname="helv", fontsize=9, color=(0.09, 0.20, 0.30))
        page.insert_htmlbox(
            pymupdf.Rect(half + 24, 10, width - 24, 36),
            f"<span>中文译文　{page_number} / {len(source)}</span>",
            css="span { font-family: sans-serif; font-size: 11pt; color: #17324d; }",
            overlay=True,
        )
        source_rect = pymupdf.Rect(20, 42, half - 20, height - 22)
        page.show_pdf_page(source_rect, source, page_index, keep_proportion=True, overlay=True)
        ordered = blocks_in_reading_order(by_page.get(page_number, []), source_page.rect.width)
        if ordered:
            body = "".join(bilingual_block_html(block) for block in ordered)
        else:
            body = '<p class="note">本页为参考文献或未提取到可可靠翻译的正文，请参阅左侧原文。</p>'
        spare, scale = page.insert_htmlbox(
            pymupdf.Rect(half + 24, 45, width - 24, height - 28),
            f"<body>{body}</body>",
            css=css,
            scale_low=0.62,
            overlay=True,
        )
        scales.append(float(scale))
        if spare == -1:
            fit_failures += 1
    output.set_metadata(
        {
            "title": f"{source_name} — 中英图文对照版",
            "subject": "左侧原文矢量页，右侧可搜索中文译文",
            "creator": "translate-academic-pdf",
        }
    )
    return output, fit_failures, scales


def build_facing_document(
    source: pymupdf.Document,
    blocks: list[TextBlock],
    source_name: str,
) -> tuple[pymupdf.Document, int, list[float]]:
    """Build full-size source pages followed by full-size translation pages.

    No source page is reduced to a thumbnail. In a two-page PDF view, the
    original figures/formulas and the corresponding translation form a facing
    spread; in a single-page view, the full original page comes first.
    """
    output = pymupdf.open()
    by_page: dict[int, list[TextBlock]] = defaultdict(list)
    for block in blocks:
        by_page[block.page_number].append(block)
    fit_failures = 0
    scales: list[float] = []
    css = """
        * { box-sizing: border-box; }
        body { font-family: sans-serif; color: #1d2a33; font-size: 9.3pt; line-height: 1.58; }
        h1 { color: #17324d; font-size: 16pt; line-height: 1.38; margin: 0 0 14pt 0; }
        h2 { color: #17324d; font-size: 11.5pt; line-height: 1.42; margin: 13pt 0 8pt 0; }
        p { margin: 0 0 8pt 0; text-align: justify; }
        .caption { color: #405563; font-size: 8.4pt; line-height: 1.48; margin-bottom: 9pt; }
        .note { color: #667985; font-size: 9pt; }
    """
    for page_index, source_page in enumerate(source):
        page_number = page_index + 1
        # Copy the source page itself, preserving its original media box,
        # vectors, images, annotations, and searchable source text.
        output.insert_pdf(source, from_page=page_index, to_page=page_index)
        page = output.new_page(
            width=source_page.rect.width,
            height=source_page.rect.height,
        )
        page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
        page.insert_htmlbox(
            pymupdf.Rect(28, 10, page.rect.width - 28, 36),
            f"<span>中文译文　对应原文第 {page_number} / {len(source)} 页</span>",
            css="span { font-family: sans-serif; font-size: 10.5pt; color: #17324d; }",
            overlay=True,
        )
        ordered = blocks_in_reading_order(
            by_page.get(page_number, []), source_page.rect.width
        )
        if ordered:
            body = "".join(bilingual_block_html(block) for block in ordered)
        else:
            body = '<p class="note">本页为参考文献或未提取到可可靠翻译的正文，请参阅上一页完整原文。</p>'
        spare, scale = page.insert_htmlbox(
            pymupdf.Rect(28, 42, page.rect.width - 28, page.rect.height - 24),
            f"<body>{body}</body>",
            css=css,
            scale_low=0.62,
            overlay=True,
        )
        scales.append(float(scale))
        if spare == -1:
            fit_failures += 1
    output.set_metadata(
        {
            "title": f"{source_name} — 原图大图与中文逐页对照版",
            "subject": "完整原文页后紧跟可搜索中文译文页",
            "creator": "translate-academic-pdf",
        }
    )
    return output, fit_failures, scales


def sample_background(page: pymupdf.Page, rect: pymupdf.Rect) -> tuple[float, float, float]:
    expanded = pymupdf.Rect(rect.x0 - 2, rect.y0 - 2, rect.x1 + 2, rect.y1 + 2) & page.rect
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=expanded, alpha=False)
    pixels = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    if min(pix.width, pix.height) < 4:
        return (1.0, 1.0, 1.0)
    ring = np.concatenate(
        [pixels[:3].reshape(-1, 3), pixels[-3:].reshape(-1, 3), pixels[:, :3].reshape(-1, 3), pixels[:, -3:].reshape(-1, 3)]
    )
    median = np.median(ring, axis=0) / 255.0
    return tuple(float(value) for value in median)


def color_hex(value: int) -> str:
    return f"#{(value >> 16) & 255:02x}{(value >> 8) & 255:02x}{value & 255:02x}"


def block_html(block: TextBlock) -> str:
    text = html.escape(block.translated).replace("\n", "<br>")
    align = "center" if block.align == pymupdf.TEXT_ALIGN_CENTER else "left"
    size = min(26.0, max(5.5, block.font_size))
    return (
        f'<div style="font-family:sans-serif;font-size:{size:.2f}pt;line-height:1.08;'
        f'text-align:{align};color:{color_hex(block.color)};margin:0;padding:0">{text}</div>'
    )


def overlay_translations(doc: pymupdf.Document, blocks: list[TextBlock]) -> tuple[int, int]:
    by_page: dict[int, list[TextBlock]] = defaultdict(list)
    for block in blocks:
        by_page[block.page_number].append(block)
    inserted = 0
    fit_failures = 0
    for page_number, page_blocks in by_page.items():
        page = doc[page_number - 1]
        for block in page_blocks:
            block.background = sample_background(page, block.rect)
        for block in page_blocks:
            page.draw_rect(block.rect, color=None, fill=block.background, overlay=True)
        for block in page_blocks:
            target_rect = pymupdf.Rect(
                max(0, block.rect.x0 - 0.6),
                max(0, block.rect.y0 - 0.6),
                min(page.rect.width, block.rect.x1 + 0.6),
                min(page.rect.height, block.rect.y1 + 0.6),
            )
            spare, _ = page.insert_htmlbox(
                target_rect,
                block_html(block),
                scale_low=0.30,
                overlay=True,
                opacity=1,
            )
            if spare == -1:
                fit_failures += 1
                page.insert_textbox(
                    target_rect,
                    block.translated,
                    fontname="china-s",
                    fontsize=max(3.5, block.font_size * 0.30),
                    lineheight=0.94,
                    color=(0, 0, 0),
                    align=block.align,
                    overlay=True,
                )
            inserted += 1
    return inserted, fit_failures


def render_rgb(page: pymupdf.Page, scale: float) -> np.ndarray:
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)


def target_script_count(text: str, target_lang: str) -> int | None:
    if target_lang.startswith("zho_"):
        return sum(bool(re.match(r"[\u3400-\u9fff]", character)) for character in text)
    return None


def translation_line_overlaps(
    document: pymupdf.Document, layout: str = "bilingual"
) -> list[dict]:
    """Detect rendered line boxes that collide in translated text areas."""
    collisions: list[dict] = []
    for page_number, page in enumerate(document, 1):
        midpoint = page.rect.width / 2
        translated_page = layout != "facing" or page_number % 2 == 0
        if not translated_page:
            continue
        lines: list[tuple[float, float, float, float, str]] = []
        for block in page.get_text("dict").get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                x0, y0, x1, y1 = line["bbox"]
                value = "".join(
                    span.get("text", "") for span in line.get("spans", [])
                ).strip()
                in_translation_area = x0 >= midpoint if layout == "bilingual" else True
                if value and in_translation_area:
                    lines.append((y0, y1, x0, x1, value))
        lines.sort(key=lambda item: (item[0], item[2]))
        for previous, current in zip(lines, lines[1:]):
            vertical_overlap = previous[1] - current[0]
            horizontal_overlap = min(previous[3], current[3]) - max(previous[2], current[2])
            if vertical_overlap > 0.15 and horizontal_overlap > 2:
                collisions.append(
                    {
                        "page": page_number,
                        "overlap_points": round(vertical_overlap, 3),
                        "previous": previous[4][:100],
                        "current": current[4][:100],
                    }
                )
    return collisions


def right_panel_line_overlaps(document: pymupdf.Document) -> list[dict]:
    """Backward-compatible bilingual-panel audit helper."""
    return translation_line_overlaps(document, "bilingual")


def visual_qc(
    source_path: Path,
    output_path: Path,
    blocks: list[TextBlock],
    scale: float,
    fit_failures: int,
    translated_characters: int,
    target_lang: str,
) -> dict:
    source = pymupdf.open(source_path)
    output = pymupdf.open(output_path)
    by_page: dict[int, list[pymupdf.Rect]] = defaultdict(list)
    for block in blocks:
        by_page[block.page_number].append(block.rect)
    page_count_match = len(source) == len(output)
    size_match = page_count_match and all(
        abs(a.rect.width - b.rect.width) < 0.01 and abs(a.rect.height - b.rect.height) < 0.01
        for a, b in zip(source, output)
    )
    total_changed = 0
    total_checked = 0
    worst_ratio = 0.0
    worst_page = 0
    if page_count_match and size_match:
        for page_number, (left_page, right_page) in enumerate(zip(source, output), 1):
            left = render_rgb(left_page, scale)
            right = render_rgb(right_page, scale)
            if left.shape != right.shape:
                size_match = False
                break
            allowed = np.zeros(left.shape[:2], dtype=bool)
            for rect in by_page[page_number]:
                x0 = max(0, int(rect.x0 * scale) - 4)
                y0 = max(0, int(rect.y0 * scale) - 4)
                x1 = min(left.shape[1], int(rect.x1 * scale) + 5)
                y1 = min(left.shape[0], int(rect.y1 * scale) + 5)
                allowed[y0:y1, x0:x1] = True
            delta = np.max(np.abs(left.astype(np.int16) - right.astype(np.int16)), axis=2)
            changed = (delta > 3) & ~allowed
            changed_count = int(changed.sum())
            checked_count = int((~allowed).sum())
            ratio = changed_count / max(1, checked_count)
            total_changed += changed_count
            total_checked += checked_count
            if ratio > worst_ratio:
                worst_ratio, worst_page = ratio, page_number
    outside_ratio = total_changed / max(1, total_checked)
    source_images = sum(len(page.get_images(full=True)) for page in source)
    output_images = sum(len(page.get_images(full=True)) for page in output)
    target_script = target_script_count(
        "".join(block.translated for block in blocks), target_lang
    )
    status = "PASS"
    if not page_count_match or not size_match or fit_failures or not translated_characters:
        status = "REVIEW"
    if worst_ratio >= 0.001:
        status = "REVIEW"
    report = {
        "status": status,
        "source": str(source_path),
        "output": str(output_path),
        "pages_source": len(source),
        "pages_output": len(output),
        "page_count_match": page_count_match,
        "page_size_match": size_match,
        "translated_blocks": len(blocks),
        "translated_characters": translated_characters,
        "target_script_characters": target_script,
        "fit_failures": fit_failures,
        "outside_change_ratio": outside_ratio,
        "worst_page": worst_page,
        "worst_page_outside_change_ratio": worst_ratio,
        "image_objects_source": source_images,
        "image_objects_output": output_images,
        "note": "Image-object counts are diagnostic; visual QC and inspection are authoritative.",
    }
    source.close()
    output.close()
    return report


def atomic_json(path: Path, data: dict) -> None:
    part = path.with_suffix(path.suffix + ".part.json")
    part.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    part.replace(path)


def load_glossary(path: Path | None, src_lang: str, tgt_lang: str) -> dict[str, str]:
    glossary = dict(DEFAULT_ZH_GLOSSARY) if (src_lang, tgt_lang) == ("eng_Latn", "zho_Hans") else {}
    if path:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            raise ValueError("glossary must be a JSON object mapping source phrases to translations")
        glossary.update(value)
    return glossary


def load_corrections(path: Path | None) -> dict[str, str]:
    """Load reviewed translations keyed by a unique source-text prefix."""
    if not path:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(target, str)
        for key, target in value.items()
    ):
        raise ValueError(
            "corrections must be a JSON object mapping unique source prefixes to reviewed translations"
        )
    return value


def apply_corrections(blocks: list[TextBlock], corrections: dict[str, str]) -> int:
    applied = 0
    for prefix, translation in corrections.items():
        matches = [block for block in blocks if block.source.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError(
                f"correction prefix must match exactly one block, got {len(matches)}: {prefix!r}"
            )
        matches[0].translated = translation.strip()
        applied += 1
    return applied


def glossary_fingerprint(glossary: dict[str, str]) -> str:
    payload = json.dumps(glossary, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def acronym_long_form(candidate: str, acronym: str) -> str:
    """Return the shortest suffix whose word initials spell the acronym."""
    words = re.findall(r"[A-Za-z]+", candidate)
    letters = "".join(character for character in acronym if character.isalpha()).upper()
    for start in range(len(words) - 1, -1, -1):
        suffix = words[start:]
        if "".join(word[0] for word in suffix).upper() == letters:
            return " ".join(suffix)
    return ""


def terminology_audit(
    blocks: list[TextBlock],
    glossary: dict[str, str],
    target_lang: str,
) -> dict:
    active_terms: list[dict] = []
    violations: list[dict] = []
    for source in sorted(glossary, key=len, reverse=True):
        pattern = source_term_pattern(source)
        matching = [block for block in blocks if pattern.search(block.source)]
        if not matching:
            continue
        target = glossary[source]
        pages = sorted({block.page_number for block in matching})
        occurrences = sum(len(pattern.findall(block.source)) for block in matching)
        active_terms.append(
            {
                "source": source,
                "target": target,
                "occurrences": occurrences,
                "pages": pages,
            }
        )
        for block in matching:
            if target not in block.translated:
                violations.append(
                    {
                        "type": "missing_canonical_term",
                        "page": block.page_number,
                        "source_term": source,
                        "required_target": target,
                        "source_excerpt": block.source[:240],
                        "translation_excerpt": block.translated[:240],
                    }
                )

    if target_lang == "zho_Hans":
        for block in blocks:
            for bad, expected in FORBIDDEN_ZH_TRANSLATIONS.items():
                if bad in block.translated:
                    violations.append(
                        {
                            "type": "forbidden_translation",
                            "page": block.page_number,
                            "found": bad,
                            "expected": expected,
                            "translation_excerpt": block.translated[:240],
                        }
                    )
    for block in blocks:
        for failure in block.protection_failures:
            violations.append(
                {
                    "type": "protected_token_corrupted",
                    "page": block.page_number,
                    "detail": failure,
                    "source_excerpt": block.source[:240],
                }
            )

    acronym_definitions: list[dict] = []
    seen_acronyms: set[tuple[str, str]] = set()
    for block in blocks:
        for match in ACRONYM_DEFINITION.finditer(block.source):
            acronym = match.group(2)
            long_form = acronym_long_form(match.group(1), acronym)
            if not long_form:
                continue
            glossary_matches = [
                source
                for source in glossary
                if source_term_pattern(source).search(long_form)
            ]
            canonical_source = max(glossary_matches, key=len) if glossary_matches else ""
            key = (long_form.lower(), acronym)
            if key in seen_acronyms:
                continue
            seen_acronyms.add(key)
            acronym_definitions.append(
                {
                    "acronym": acronym,
                    "source_long_form": long_form,
                    "canonical_source": canonical_source or None,
                    "canonical_target": glossary.get(canonical_source) if canonical_source else None,
                    "page": block.page_number,
                }
            )

    for item in acronym_definitions:
        if not item["canonical_target"]:
            violations.append(
                {
                    "type": "unresolved_acronym_definition",
                    "page": item["page"],
                    "acronym": item["acronym"],
                    "source_long_form": item["source_long_form"],
                    "expected": "add a canonical translation to the glossary or explicitly preserve it",
                }
            )

    return {
        "status": "PASS" if not violations else "REVIEW",
        "active_glossary_terms": active_terms,
        "acronym_definitions": acronym_definitions,
        "violations": violations,
    }


def preflight_term_report(
    blocks: list[TextBlock],
    glossary: dict[str, str],
    target_lang: str,
) -> dict:
    audit = terminology_audit(blocks, glossary, target_lang)
    unresolved = [
        item for item in audit["acronym_definitions"] if not item["canonical_target"]
    ]
    return {
        "status": "REVIEW_TERMS" if unresolved else "READY",
        "note": (
            "Review acronym definitions and add unfamiliar domain terms to the glossary "
            "before final translation. An unresolved acronym is a review cue, not proof that it needs translation."
        ),
        "active_glossary_terms": audit["active_glossary_terms"],
        "acronym_definitions": audit["acronym_definitions"],
        "unresolved_acronym_definitions": unresolved,
    }


def discover_pdfs(items: list[str], recursive: bool) -> list[Path]:
    discovered: list[Path] = []
    for item in items:
        matches = [Path(value) for value in glob.glob(item, recursive=recursive)]
        if not matches:
            matches = [Path(item)]
        for path in matches:
            if path.is_dir():
                pattern = "**/*.pdf" if recursive else "*.pdf"
                discovered.extend(sorted(path.glob(pattern)))
            elif path.is_file() and path.suffix.lower() == ".pdf":
                discovered.append(path)
    unique: list[Path] = []
    seen: set[Path] = set()
    for path in discovered:
        resolved = path.resolve()
        if resolved not in seen:
            unique.append(resolved)
            seen.add(resolved)
    return unique


def translated_suffix(target_lang: str, explicit: str | None) -> str:
    if explicit:
        return explicit if explicit.startswith("_") else f"_{explicit}"
    return f"_{TARGET_SHORT_NAMES.get(target_lang, target_lang.replace('_', '-'))}"


def build_one(
    source_path: Path,
    output_path: Path,
    translator,
    target_lang: str,
    glossary: dict[str, str],
    translate_figure_labels: bool,
    translate_references: bool,
    run_qc: bool,
    qc_scale: float,
    allow_sparse_text: bool,
    layout: str,
    corrections: dict[str, str],
) -> dict:
    doc = pymupdf.open(source_path)
    source_page_count = len(doc)
    blocks, chunks = collect_blocks(
        doc,
        target_lang,
        glossary,
        translate_figure_labels,
        translate_references,
    )
    extracted_characters = sum(len(block.source) for block in blocks)
    if not allow_sparse_text and extracted_characters < max(200, len(doc) * 40):
        doc.close()
        raise RuntimeError(
            f"very little extractable prose in {source_path.name}; OCR the PDF first "
            "or pass --allow-sparse-text after inspection"
        )
    print(
        f"{source_path.name}: {len(doc)} pages, {len(blocks)} blocks, {len(chunks)} chunks",
        flush=True,
    )
    outputs, cache_hits, cache_misses = translator.translate(chunks)
    assign_translations(blocks, outputs, target_lang)
    applied_corrections = apply_corrections(blocks, corrections)
    term_report = terminology_audit(blocks, glossary, target_lang)
    inserted = len(blocks)
    bilingual_scales: list[float] = []
    if layout == "bilingual":
        result_doc, fit_failures, bilingual_scales = build_bilingual_document(
            doc, blocks, source_path.stem
        )
    elif layout == "facing":
        result_doc, fit_failures, bilingual_scales = build_facing_document(
            doc, blocks, source_path.stem
        )
    else:
        inserted, fit_failures = overlay_translations(doc, blocks)
        result_doc = doc
    output_path.parent.mkdir(parents=True, exist_ok=True)
    part = output_path.with_suffix(".part.pdf")
    if layout == "overlay":
        metadata = dict(doc.metadata)
        metadata.update(
            {
                "title": f"{source_path.stem} — translated ({target_lang})",
                "subject": "Layout-preserving machine translation draft",
                "creator": "translate-academic-pdf",
            }
        )
        result_doc.set_metadata(metadata)
    if layout in {"bilingual", "facing"}:
        # This is a newly composed document, so stream cleanup safely removes
        # duplicate page resources without touching the embedded source forms.
        result_doc.save(
            part,
            garbage=4,
            clean=True,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
        )
    else:
        # Preserve every source resource. Overlay mode must avoid garbage
        # collection because duplicated/masked images may be significant.
        result_doc.save(
            part,
            garbage=0,
            clean=False,
            deflate=True,
            deflate_images=False,
            deflate_fonts=True,
        )
    if result_doc is not doc:
        result_doc.close()
    doc.close()
    part.replace(output_path)
    translated_characters = sum(len(block.translated) for block in blocks)
    if run_qc and layout == "overlay":
        report = visual_qc(
            source_path,
            output_path,
            blocks,
            qc_scale,
            fit_failures,
            translated_characters,
            target_lang,
        )
    elif run_qc:
        rendered = pymupdf.open(output_path)
        extracted_output = "".join(page.get_text() for page in rendered)
        page_sizes = [(round(page.rect.width, 1), round(page.rect.height, 1)) for page in rendered]
        line_collisions = translation_line_overlaps(rendered, layout)
        rendered.close()
        minimum_text_scale = min(bilingual_scales, default=1.0)
        expected_pages = source_page_count * 2 if layout == "facing" else source_page_count
        report = {
            "status": "PASS"
            if (
                fit_failures == 0
                and len(page_sizes) == expected_pages
                and not line_collisions
                and minimum_text_scale >= 0.75
            )
            else "REVIEW",
            "source": str(source_path),
            "output": str(output_path),
            "layout": layout,
            "pages_source": source_page_count,
            "pages_output": len(page_sizes),
            "expected_output_pages": expected_pages,
            "page_count_match": len(page_sizes) == expected_pages,
            "page_sizes_output": page_sizes,
            "source_pages_embedded_as_vector_content": True,
            "translated_blocks": inserted,
            "translated_characters": translated_characters,
            "target_script_characters": target_script_count(extracted_output, target_lang),
            "fit_failures": fit_failures,
            "minimum_text_scale": minimum_text_scale,
            "translation_line_overlap_count": len(line_collisions),
            "translation_line_overlaps": line_collisions,
        }
    else:
        report = {
            "status": "QC_SKIPPED",
            "source": str(source_path),
            "output": str(output_path),
            "translated_blocks": inserted,
            "translated_characters": translated_characters,
            "fit_failures": fit_failures,
        }
    report.update(
        {
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "terminology_status": term_report["status"],
            "terminology_violations": len(term_report["violations"]),
            "active_glossary_terms": len(term_report["active_glossary_terms"]),
            "acronym_definitions": len(term_report["acronym_definitions"]),
            "reviewed_corrections": applied_corrections,
        }
    )
    if term_report["violations"]:
        report["status"] = "REVIEW"
    qc_path = output_path.with_suffix(".qc.json")
    terms_path = output_path.with_suffix(".terms.json")
    atomic_json(qc_path, report)
    atomic_json(terms_path, term_report)
    print(
        f"wrote {output_path.name}: status={report['status']}, blocks={inserted}, "
        f"fit_failures={fit_failures}, term_violations={len(term_report['violations'])}",
        flush=True,
    )
    return report


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Translate text-based academic PDFs while preserving their original layout and figures."
    )
    parser.add_argument("inputs", nargs="+", help="PDF files, directories, or shell-style patterns")
    parser.add_argument("--output-dir", type=Path, default=Path("translated"))
    parser.add_argument("--recursive", action="store_true", help="Search input directories recursively")
    parser.add_argument("--src-lang", default="eng_Latn", help="NLLB source language code")
    parser.add_argument("--tgt-lang", default="zho_Hans", help="NLLB target language code")
    parser.add_argument(
        "--backend",
        choices=("openai", "bing", "google", "nllb"),
        default="openai",
        help="openai is quality-first; bing, google, and nllb are draft backends",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Hugging Face model for --backend nllb")
    parser.add_argument(
        "--llm-model",
        default=os.environ.get("OPENAI_MODEL", ""),
        help="model for --backend openai; default: OPENAI_MODEL",
    )
    parser.add_argument(
        "--llm-base-url",
        default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        help="OpenAI-compatible API base URL",
    )
    parser.add_argument(
        "--api-key-env",
        default="OPENAI_API_KEY",
        help="environment variable containing the API key",
    )
    parser.add_argument("--request-timeout", type=float, default=180.0)
    parser.add_argument(
        "--no-review-pass",
        action="store_true",
        help="disable the default second LLM pass that compares the draft against the source",
    )
    parser.add_argument("--device", default="auto", help="auto, cpu, cuda, cuda:0, or mps")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--cache-dir", type=Path, help="default: OUTPUT_DIR/.translation-cache")
    parser.add_argument("--glossary", type=Path, help="JSON object of source phrase to target phrase")
    parser.add_argument(
        "--corrections",
        type=Path,
        help="reviewed JSON overrides mapping a unique source-text prefix to its final translation",
    )
    parser.add_argument("--suffix", help="output stem suffix; default is derived from target language")
    parser.add_argument(
        "--layout",
        choices=("facing", "bilingual", "overlay"),
        default="overlay",
        help="overlay is the lightweight in-place fallback; facing and bilingual are review layouts",
    )
    parser.add_argument("--force", action="store_true", help="replace existing translated PDFs")
    parser.add_argument("--translate-figure-labels", action="store_true")
    parser.add_argument(
        "--translate-references",
        action="store_true",
        help="translate bibliography entries; preserved verbatim by default",
    )
    parser.add_argument(
        "--terms-only",
        action="store_true",
        help="write preflight term/acronym reports without calling a translation backend",
    )
    parser.add_argument("--allow-sparse-text", action="store_true")
    parser.add_argument("--no-qc", action="store_true")
    parser.add_argument("--qc-scale", type=float, default=0.85)
    parser.add_argument("--strict-qc", action="store_true", help="return nonzero if any report needs review")
    return parser


def main() -> int:
    args = make_parser().parse_args()
    if args.batch_size < 1 or args.qc_scale <= 0 or args.request_timeout <= 0:
        raise SystemExit("--batch-size, --qc-scale, and --request-timeout must be positive")
    pdfs = discover_pdfs(args.inputs, args.recursive)
    if not pdfs:
        raise SystemExit("No PDF files found")
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    suffix = translated_suffix(args.tgt_lang, args.suffix)
    targets = [(pdf, output_dir / f"{pdf.stem}{suffix}.pdf") for pdf in pdfs]
    duplicate_targets = {target for _, target in targets if sum(item == target for _, item in targets) > 1}
    if duplicate_targets:
        raise SystemExit(f"Duplicate output names: {', '.join(path.name for path in duplicate_targets)}")
    pending = []
    for source, output in targets:
        if output.exists() and not args.force:
            print(f"skip existing {output}", flush=True)
        else:
            pending.append((source, output))
    if not pending:
        return 0

    glossary = load_glossary(args.glossary, args.src_lang, args.tgt_lang)
    corrections = load_corrections(args.corrections)
    quality_fingerprint = glossary_fingerprint(glossary)
    if args.terms_only:
        for source, output in targets:
            document = pymupdf.open(source)
            blocks, _ = collect_blocks(
                document,
                args.tgt_lang,
                glossary,
                args.translate_figure_labels,
                args.translate_references,
            )
            term_report = preflight_term_report(blocks, glossary, args.tgt_lang)
            term_report["source"] = str(source)
            terms_path = output.with_suffix(".terms.json")
            atomic_json(terms_path, term_report)
            document.close()
            print(f"wrote {terms_path.name}: status={term_report['status']}", flush=True)
        return 0
    cache_dir = (args.cache_dir or output_dir / ".translation-cache").resolve()
    cache = TranslationCache(cache_dir / "translations.jsonl")
    if args.backend == "openai":
        api_key = os.environ.get(args.api_key_env, "")
        translator = OpenAICompatibleTranslator(
            args.llm_model,
            args.src_lang,
            args.tgt_lang,
            args.llm_base_url,
            api_key,
            cache,
            quality_fingerprint,
            args.request_timeout,
            not args.no_review_pass,
        )
    elif args.backend == "google":
        translator = GoogleTranslator(
            args.src_lang,
            args.tgt_lang,
            cache,
            quality_fingerprint,
            args.request_timeout,
            args.batch_size,
        )
    elif args.backend == "bing":
        translator = BingTranslator(
            args.src_lang,
            args.tgt_lang,
            cache,
            quality_fingerprint,
            args.request_timeout,
            args.batch_size,
        )
    else:
        translator = NLLBTranslator(
            args.model,
            args.src_lang,
            args.tgt_lang,
            args.device,
            args.batch_size,
            cache,
            quality_fingerprint,
        )
    review_needed = False
    for source, output in pending:
        try:
            report = build_one(
                source,
                output,
                translator,
                args.tgt_lang,
                glossary,
                args.translate_figure_labels,
                args.translate_references,
                not args.no_qc,
                args.qc_scale,
                args.allow_sparse_text,
                args.layout,
                corrections,
            )
            review_needed |= report["status"] == "REVIEW"
        except Exception as error:
            print(f"ERROR {source}: {error}", file=sys.stderr, flush=True)
            return 1
    return 2 if args.strict_qc and review_needed else 0


if __name__ == "__main__":
    sys.exit(main())
