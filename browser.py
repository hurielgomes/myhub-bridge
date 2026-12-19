from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import unquote, unquote_to_bytes, urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


class MyHubBrowser:
    def __init__(self, config: dict[str, Any]):
        self.cfg = config
        root = Path(__file__).resolve().parent
        self.profile = root / config["paths"]["profile"]
        self.profile.mkdir(parents=True, exist_ok=True)
        self.pw = self.context = self.page = None
        self.last_capture: dict[str, Any] | None = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def open(self, chat_url: str | None = None) -> None:
        self.pw = sync_playwright().start()
        self.context = self.pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile),
            headless=False,
            viewport=self.cfg["browser"]["viewport"],
            accept_downloads=True,
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.goto(chat_url or self.cfg["url"], wait_until="domcontentloaded")
        self.page.wait_for_timeout(1200)
        logging.info("Página aberta: %s", self.page.url)

    def close(self) -> None:
        try:
            if self.context:
                self.context.close()
        finally:
            if self.pw:
                self.pw.stop()
            self.context = self.pw = self.page = None

    def visible(self, selectors: list[str]):
        for selector in selectors:
            try:
                locator = self.page.locator(selector).first
                if locator.count() and locator.is_visible():
                    return locator
            except Exception:
                continue
        return None

    def _login_screen_detected(self) -> bool:
        """Detecta login por sinais estruturais, não por palavras soltas da conversa.

        O seletor genérico `text=Entrar` pode coincidir com conteúdo de mensagens
        antigas e provocar falso positivo apenas em determinados chats.
        """
        if not self.page:
            return True
        try:
            from urllib.parse import urlparse
            path = urlparse(self.page.url).path.lower().rstrip("/")
            if path in {"/login", "/signin", "/sign-in", "/auth", "/entrar"}:
                return True
        except Exception:
            pass
        structural = [
            "input[type='password']",
            "input[autocomplete='current-password']",
            "form[action*='login' i] input",
        ]
        return self.visible(structural) is not None

    def ensure_login(self, *, interactive: bool = True) -> None:
        if self._login_screen_detected():
            if not interactive:
                raise RuntimeError(
                    f"O MyHub abriu uma tela de autenticação ({self.page.url}). "
                    "Execute login.bat, autentique-se e tente novamente."
                )
            input("O MyHub parece solicitar login. Entre na conta na janela e pressione ENTER aqui...")
        if self._login_screen_detected():
            raise RuntimeError("A página ainda parece estar na tela de login.")
    def navigate(self, chat_url: str | None = None) -> None:
        """Navega para outro chat sem reiniciar Playwright/Chromium."""
        target = chat_url or self.cfg["url"]
        if not self.page:
            raise RuntimeError("Navegador MyHub ainda não foi iniciado.")
        if self.page.url.rstrip("/") != target.rstrip("/"):
            self.page.goto(target, wait_until="domcontentloaded")
            self.page.wait_for_timeout(500)

    def start_new_chat(self) -> None:
        """Abre explicitamente um chat vazio e valida o estado antes do envio.

        O HTML inspecionado do MyHub apresenta o link de criação como a[href="/chat"]
        no cabeçalho da lista de conversas. Não basta navegar para a URL base:
        a aplicação pode restaurar a conversa anterior automaticamente.
        """
        if not self.page:
            raise RuntimeError("Navegador MyHub ainda não foi iniciado.")

        # Prioriza o link visível "Chat" no cabeçalho da barra lateral, que no
        # HTML observado aponta para /chat (ação de iniciar conversa).
        candidates = self.page.locator('a[href="/chat"]').filter(
            has=self.page.locator("text=Chat")
        )
        clicked = False
        try:
            for index in range(candidates.count()):
                item = candidates.nth(index)
                if item.is_visible():
                    item.click(timeout=5000)
                    clicked = True
                    break
        except Exception:
            clicked = False

        if not clicked:
            # Fallback conservador: tenta o link exato no cabeçalho da sidebar.
            fallback = self.page.locator('[data-slot="sidebar-header"] a[href="/chat"]').first
            if fallback.count() and fallback.is_visible():
                fallback.click(timeout=5000)
                clicked = True

        if not clicked:
            raise RuntimeError(
                "Não foi possível acionar 'Chat' para iniciar uma conversa nova. "
                "Nenhum prompt foi enviado; confira a interface do MyHub."
            )

        try:
            self.page.wait_for_url(lambda url: url.path.rstrip("/") == "/chat", timeout=10000)
        except Exception:
            pass
        self.page.wait_for_timeout(700)

        # Se o MyHub redirecionar para uma conversa antiga, interrompe antes de
        # enviar qualquer conteúdo nela.
        from urllib.parse import urlparse
        path = urlparse(self.page.url).path.rstrip("/")
        if path != "/chat":
            raise RuntimeError(
                f"O MyHub não confirmou uma conversa nova (URL atual: {self.page.url}). "
                "Nenhum prompt foi enviado para evitar misturar roteiros."
            )

        box = self.composer()
        try:
            content = (box.input_value() or "").strip()
        except Exception:
            content = (box.text_content() or "").strip()
        if content:
            raise RuntimeError(
                "A tela de nova conversa abriu com o campo de mensagem preenchido. "
                "Envio cancelado por segurança."
            )

        if self._assistant_messages().count() > 0:
            raise RuntimeError(
                "A tela aberta ainda contém mensagens de uma conversa anterior. "
                "Envio cancelado por segurança."
            )

        logging.info("Nova conversa confirmada; campo vazio e sem mensagens anteriores.")

    def composer(self):
        candidates = self.cfg["selectors"].get("composer", []) + [
            'textarea[placeholder]', "textarea",
            '[contenteditable="true"][role="textbox"]',
            '[contenteditable="true"]', '[role="textbox"]',
        ]
        locator = self.visible(candidates)
        if not locator:
            raise RuntimeError("Campo de mensagem não localizado. Ajuste selectors.composer em config.json.")
        return locator

    def _assistant_messages(self):
        custom = self.cfg["selectors"].get("assistant_messages", [])
        if custom:
            for selector in custom:
                try:
                    loc = self.page.locator(selector)
                    if loc.count():
                        return loc
                except Exception:
                    continue
        selector = (
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' max-w-[812px] ')]"
            "/div[contains(concat(' ', normalize-space(@class), ' '), ' space-y-4 ')]"
            "/div[contains(concat(' ', normalize-space(@class), ' '), ' flex-col ') "
            "and not(contains(concat(' ', normalize-space(@class), ' '), ' max-w-[600px] '))]"
        )
        return self.page.locator(f"xpath={selector}")

    @staticmethod
    def _code_element_text(code) -> str:
        """Extrai texto literal do code block, ignorando números CSS de linha."""
        try:
            line_nodes = code.locator(
                "xpath=./span[contains(concat(' ', normalize-space(@class), ' '), ' block ')]"
            )
            if line_nodes.count():
                return "\n".join((line_nodes.nth(i).text_content() or "") for i in range(line_nodes.count())).strip("\r\n")
        except Exception:
            pass
        try:
            return (code.text_content() or "").strip("\r\n")
        except Exception:
            return (code.inner_text() or "").strip("\r\n")

    @staticmethod
    def _infer_svg_filename(content: str) -> str:
        """Infere o nome do arquivo pelo id da raiz SVG, quando não há título explícito."""
        try:
            candidates = MyHubBrowser._complete_svg_candidates(content)
            if candidates:
                root = ET.fromstring(candidates[0])
                internal_id = str(root.attrib.get("id") or "").strip()
                if internal_id:
                    safe = re.sub(r"[^\w.-]+", "_", internal_id, flags=re.UNICODE).strip("._-")
                    if safe:
                        return safe[:110] + ".svg"
        except Exception:
            pass
        return ""

    @staticmethod
    def _filename_from_code_element(element) -> str:
        """Lê data-filename ou o título h1-h6 imediatamente associado ao bloco."""
        try:
            value = element.evaluate("""el => {
                const direct = el.getAttribute('data-filename') || el.getAttribute('title');
                if (direct) return direct.trim();
                let node = el.previousElementSibling;
                for (let i = 0; node && i < 5; i++, node = node.previousElementSibling) {
                    if (/^H[1-6]$/.test(node.tagName)) return (node.innerText || node.textContent || '').trim();
                }
                let parent = el.parentElement;
                for (let depth = 0; parent && depth < 3; depth++, parent = parent.parentElement) {
                    node = parent.previousElementSibling;
                    for (let i = 0; node && i < 4; i++, node = node.previousElementSibling) {
                        if (/^H[1-6]$/.test(node.tagName)) return (node.innerText || node.textContent || '').trim();
                    }
                }
                return '';
            }""")
            value = str(value or "").strip().strip('"\'')
            match = re.search(r"([^\s\"'<>]+\.(?:svg|json|xml))\s*$", value, re.I)
            return Path(match.group(1)).name if match else ""
        except Exception:
            return ""

    def _code_blocks_from_container(self, container, *, source: str) -> list[dict[str, str]]:
        """Extrai todos os blocos de código preservando idioma e nome mostrado no heading."""
        extracted: list[dict[str, str]] = []
        blocks = container.locator('[data-streamdown="code-block"]')
        wrapped = blocks.count() > 0
        if not wrapped:
            blocks = container.locator("pre")
        for block_index in range(blocks.count()):
            block = blocks.nth(block_index)
            language = (block.get_attribute("data-language") or "").strip().lower() if wrapped else ""
            body_matches = block.locator('[data-streamdown="code-block-body"]') if wrapped else block
            body = body_matches.first if body_matches.count() else block
            code = body.locator("pre code").first if body.count() else block.locator("pre code").first
            if not code.count():
                code = body.locator("code").first if body.count() else block.locator("code").first
            if not code.count() and not wrapped:
                code = block.locator("code").first
            if not code.count():
                continue
            content = self._code_element_text(code)
            if not content.strip():
                continue
            if not language:
                classes = " ".join(filter(None, [
                    code.get_attribute("class"), block.get_attribute("class")
                ]))
                language_match = re.search(r"language-([\w+#.-]+)", classes, re.I)
                language = language_match.group(1).lower() if language_match else "text"
            filename = self._filename_from_code_element(block)
            if not filename:
                filename = self._filename_from_code_element(code)
            if not filename and (language in {"svg", "xml"} or re.search(r"<svg\b", content[:20000], re.I)):
                filename = self._infer_svg_filename(content)
            extracted.append({
                "index": str(len(extracted) + 1),
                "language": language or "text",
                "filename": filename,
                "content": content,
                "source": source,
            })
        return extracted

    @staticmethod
    def _extract_svg_from_srcdoc(srcdoc: str) -> str | None:
        """Extrai um SVG íntegro do srcdoc do iframe de visualização do MyHub."""
        from html import unescape
        source = str(srcdoc or "")
        candidates = MyHubBrowser._complete_svg_candidates(source)
        if not candidates:
            candidates = MyHubBrowser._complete_svg_candidates(unescape(source))
        return max(candidates, key=len) if candidates else None

    def _code_panel_capture(self) -> dict[str, Any]:
        """Captura código real do painel lateral (<aside>), não apenas o resumo da mensagem."""
        result: dict[str, Any] = {"title": "", "code_blocks": [], "signature": ""}
        try:
            asides = self.page.locator("aside")
            for aside_index in range(asides.count() - 1, -1, -1):
                aside = asides.nth(aside_index)
                if not aside.is_visible():
                    continue
                if not aside.locator('[data-streamdown="code-block"]').count() and not aside.locator("pre code").count():
                    continue
                try:
                    heading = aside.locator("header h2").first
                    if heading.count():
                        result["title"] = (heading.inner_text() or "").strip()
                except Exception:
                    pass
                extracted = self._code_blocks_from_container(aside, source="myhub_code_panel")
                if extracted:
                    panel_title = result["title"]
                    if len(extracted) == 1 and not extracted[0].get("filename"):
                        title_match = re.search(r"([^\s]+\.(?:svg|json|xml))\s*$", panel_title, re.I)
                        if title_match:
                            extracted[0]["filename"] = Path(title_match.group(1)).name
                    result["code_blocks"] = extracted
                    material = panel_title + "\n" + "\n".join(
                        item["language"] + "\n" + item["content"] for item in extracted
                    )
                    result["signature"] = hashlib.sha256(material.encode("utf-8")).hexdigest()
                    return result
        except Exception:
            logging.exception("Erro ao capturar painel lateral de código do MyHub")
        return result

    @staticmethod
    def _merge_code_blocks(*groups: list[dict[str, str]]) -> list[dict[str, str]]:
        merged: list[dict[str, str]] = []
        positions: dict[str, int] = {}
        for group in groups:
            for original in group or []:
                item = dict(original)
                content = str(item.get("content", ""))
                language = str(item.get("language", "text")).lower()
                digest = hashlib.sha256((language + "\0" + content.strip()).encode("utf-8")).hexdigest()
                if not content.strip():
                    continue
                if digest in positions:
                    # Se a mesma fonte aparece na mensagem e no painel, preserva o nome
                    # específico que uma das representações possa trazer.
                    current = merged[positions[digest]]
                    if item.get("filename") and not current.get("filename"):
                        current["filename"] = item["filename"]
                    if item.get("source") == "myhub_code_panel" and current.get("source") != "myhub_code_panel":
                        current["source"] = item["source"]
                    continue
                item["index"] = str(len(merged) + 1)
                positions[digest] = len(merged)
                merged.append(item)
        return merged

    def assistant_capture(self) -> dict[str, Any]:
        """Captura texto, vários blocos de código e separadamente o painel lateral."""
        result: dict[str, Any] = {
            "text": "", "code_blocks": [], "has_attachment": False,
            "code_panel": {"title": "", "code_blocks": [], "signature": ""},
        }
        try:
            messages = self._assistant_messages()
            for index in range(messages.count() - 1, -1, -1):
                message = messages.nth(index)
                content = message.locator(
                    "xpath=.//div[contains(concat(' ', normalize-space(@class), ' '), ' flex-1 ') "
                    "and contains(concat(' ', normalize-space(@class), ' '), ' min-w-0 ') "
                    "and contains(concat(' ', normalize-space(@class), ' '), ' break-words ')]"
                    "/div[contains(concat(' ', normalize-space(@class), ' '), ' space-y-4 ')]"
                )
                if not content.count():
                    content = message
                target = content.last if content.count() else message
                text = target.inner_text().strip()
                code_blocks = self._code_blocks_from_container(target, source="assistant_message")
                has_attachment = self._message_has_download(message)
                if text or code_blocks or has_attachment:
                    result.update(text=text, code_blocks=code_blocks, has_attachment=has_attachment)
                    break
        except Exception:
            logging.exception("Erro ao capturar mensagem do assistente")
        # O painel de código é irmão da conversa; o preview SVG é outro tipo de painel
        # e é capturado sob demanda ao abrir cada cartão de arquivo.
        result["code_panel"] = self._code_panel_capture()
        return result

    def assistant_text(self) -> str:
        return str(self.assistant_capture().get("text", ""))

    def _message_has_download(self, message) -> bool:
        selectors = [
            "a[download]", "a[href*='.svg' i]", "a[href*='.json' i]", "a[href*='.html' i]",
            "button[aria-label*='download' i]", "button[aria-label*='baixar' i]",
            "[role='button'][aria-label*='download' i]", "[role='button'][aria-label*='baixar' i]",
            "[data-testid*='attachment' i]", "[data-testid*='file' i]",
            "button:has-text('.svg')", "button:has-text('.json')",
            "[role='button']:has-text('.svg')", "[role='button']:has-text('.json')",
            "button:has-text('Baixar')", "button:has-text('Download')",
        ]
        for selector in selectors:
            try:
                locs = message.locator(selector)
                for index in range(min(locs.count(), 16)):
                    loc = locs.nth(index)
                    try:
                        inside_code = loc.evaluate("el => !!el.closest('[data-streamdown=\"code-block\"]')")
                        if inside_code:
                            continue
                    except Exception:
                        pass
                    return True
            except Exception:
                continue
        # O cartão de arquivo pode não ter .svg no título nem botão de download:
        # o tipo vem em um span independente (ex.: título + span "svg").
        try:
            cards = message.locator("button, [role='button']")
            for index in range(min(cards.count(), 48)):
                card = cards.nth(index)
                try:
                    if card.evaluate("el => !!el.closest('[data-streamdown=\"code-block\"]')"):
                        continue
                    has_file_type = card.evaluate(
                        "el => [...el.querySelectorAll('span')].some(n => /^(svg|json|xml|html|htm)$/i.test((n.innerText || n.textContent || '').trim()))"
                    )
                    if has_file_type:
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def generating(self) -> bool:
        selectors = self.cfg["selectors"].get("stop_generating", []) + [
            'button[aria-label*="Parar" i]', 'button[aria-label*="Stop" i]',
            'button:has-text("Parar geração")', 'button:has-text("Stop generating")',
        ]
        return self.visible(selectors) is not None

    MODEL_LABELS = {
        "GPT-6 Luna": ["GPT-6 Luna"],
        "Claude Haiku 5.5": ["Claude Haiku 5.5"],
        "Claude Sonnet 5.5": ["Claude Sonnet 5.5"],
        "Gemini 2.5 Flash": ["Gemini 2.5 Flash"],
        "Gemini 3.8 Flash": ["Gemini 3.8 Flash"],
        "DeepSeek v4 Flash": ["DeepSeek v4 Flash", "Deepseak v4 Flash", "DeepSeek V4 Flash"],
        "Grok 4.3": ["Grok 4.3"],
        "MyHubNitro": ["MyHubNitro", "MyHub Nitro", "MyHub Nitro AI"],
    }

    @staticmethod
    def _model_text_variants(model_name: str) -> list[str]:
        known = MyHubBrowser.MODEL_LABELS
        if model_name in known:
            return known[model_name]
        folded = str(model_name).strip().casefold()
        for canonical, variants in known.items():
            if folded == canonical.casefold() or any(folded == v.casefold() for v in variants):
                return variants
        return [str(model_name).strip()]

    def _current_model_trigger(self):
        """Localiza o seletor do modelo no cabeçalho do chat."""
        try:
            direct = self.page.locator('[data-tour="model-selector"]').first
            if direct.count() and direct.is_visible():
                return direct
        except Exception:
            pass
        names = [variant for variants in self.MODEL_LABELS.values() for variant in variants]
        # O seletor fica no cabeçalho; restringimos por texto conhecido para não clicar
        # em menções ao nome do modelo dentro do histórico da conversa.
        for name in names:
            for selector in (f'button:has-text("{name}")', f'[role="button"]:has-text("{name}")'):
                try:
                    loc = self.page.locator(selector).first
                    if loc.count() and loc.is_visible():
                        box = loc.bounding_box()
                        if box and box.get("y", 9999) < 180:
                            return loc
                except Exception:
                    continue
        # Algumas versões do site usam um elemento textual dentro do botão.
        for name in names:
            try:
                text_loc = self.page.get_by_text(name, exact=True).first
                if not text_loc.count() or not text_loc.is_visible():
                    continue
                for xpath in (
                    "xpath=ancestor-or-self::button[1]",
                    "xpath=ancestor-or-self::*[@role='button'][1]",
                ):
                    parent = text_loc.locator(xpath)
                    if parent.count() and parent.is_visible():
                        box = parent.bounding_box()
                        if box and box.get("y", 9999) < 180:
                            return parent
            except Exception:
                continue
        return None

    def select_model(self, model_name: str | None) -> None:
        """Seleciona e confirma o modelo no menu real do MyHub; não envia silenciosamente no modelo errado."""
        if not model_name:
            return
        original_model_name = str(model_name).strip()
        variants = [original_model_name]

        for variant in self._model_text_variants(original_model_name):
            if variant.casefold() not in [v.casefold() for v in variants]:
                variants.append(variant)
        trigger = self._current_model_trigger()
        if trigger:
            try:
                current = (trigger.inner_text() or "").strip()
                if any(v.casefold() in current.casefold() for v in variants):
                    logging.info("Modelo MyHub já selecionado: %s", model_name)
                    return
            except Exception:
                pass
        # Configuração explícita, quando o usuário já tiver descoberto os seletores.
        model_cfg = self.cfg.get("model_selection", {})
        configured_trigger = self.visible(model_cfg.get("trigger_selectors", [])) if model_cfg.get("trigger_selectors") else None
        trigger = configured_trigger or trigger
        if not trigger:
            raise RuntimeError(
                "Não localizei o seletor de modelo no cabeçalho do MyHub. "
                "Nenhuma mensagem foi enviada; confira se o chat está aberto e logado."
            )
        trigger.click()
        self.page.wait_for_timeout(350)

        # O seletor atual do MyHub usa busca para localizar modelos.
        search = None
        for locator in (self.page.get_by_placeholder("Buscar modelo...", exact=True),
                        self.page.locator('input[placeholder="Buscar modelo..."]')):
            try:
                candidate = locator.first
                if candidate.count() and candidate.is_visible():
                    search = candidate
                    break
            except Exception:
                pass
        if search:
            search.fill(variants[0])
            self.page.wait_for_timeout(700)


        option = None

        # Primeiro tenta o identificador exclusivo do modelo.
        # É mais confiável do que procurar pelo texto exibido.
        try:
            nitro_option = self.page.locator(
                '[id="model-option-MYHUB_NITRO"]'
            )

            if nitro_option.count() and nitro_option.is_visible():
                option = nitro_option
                logging.info("Modelo localizado pelo ID: MYHUB_NITRO")

        except Exception:
            logging.exception("Falha ao localizar MyHUB Nitro pelo ID")

        # Fallback para os demais modelos.
        if not option:
            for variant in variants:
                for role in ("option", "menuitem"):
                    try:
                        loc = self.page.get_by_role(
                            role,
                            name=variant,
                            exact=True
                        ).last

                        if loc.count() and loc.is_visible():
                            option = loc
                            break

                    except Exception:
                        pass

                if option:
                    break

                try:
                    loc = self.page.get_by_text(
                        variant,
                        exact=True
                    ).last

                    if loc.count() and loc.is_visible():
                        option = loc

                except Exception:
                    pass

                if option:
                    break

                templates = model_cfg.get("option_selectors", [])

                if templates:
                    option = self.visible([
                        x.replace("{model}", variant)
                        for x in templates
                    ])

                    if option:
                        break

        if not option:
            raise RuntimeError(
                f"O menu do MyHub abriu, mas não encontrei o modelo '{model_name}'. "
                "Nenhuma mensagem foi enviada. Confira o nome exibido no seletor."
            )
        option.click()
        self.page.wait_for_timeout(500)

        # Confirmação pelo texto do cabeçalho; o menu deve ter fechado e o modelo deve estar visível.
        selected = self._current_model_trigger()
        try:
            selected_text = (selected.inner_text() or "") if selected else ""
        except Exception:
            selected_text = ""
        if not selected or not any(v.casefold() in selected_text.casefold() for v in variants):
            # Em layouts com cabeçalho não clicável, confirma presença no topo da página.
            confirmed = False
            for variant in variants:
                try:
                    loc = self.page.get_by_text(variant, exact=True).first
                    box = loc.bounding_box() if loc.count() and loc.is_visible() else None
                    if box and box.get("y", 9999) < 180:
                        confirmed = True
                        break
                except Exception:
                    continue
            if not confirmed:
                raise RuntimeError(
                    f"Não consegui confirmar a seleção do modelo '{model_name}'. A mensagem não foi enviada."
                )
        logging.info("Modelo solicitado selecionado: %s", model_name)

    @staticmethod
    def _expected_extensions(expected_outputs: list[str] | None) -> set[str]:
        if not expected_outputs:
            return set()
        extensions = set()
        for item in expected_outputs:
            key = str(item).lower().strip().lstrip(".")
            if key in {"html", "htm", "text/html"}:
                extensions.add(".html")
            elif key in {"svg", "image/svg+xml"}:
                extensions.add(".svg")
            elif key in {"json", "json_sidecar", "sidecar"}:
                extensions.add(".json")
            elif key in {"xml"}:
                extensions.add(".xml")
        return extensions

    def _attachment_candidates(self):
        """Localiza anexos do MyHub, inclusive cartões cujo título não tem extensão.

        O MyHub pode renderizar o nome e o tipo em spans separados:
        <span>Cesto perfurado suspenso</span><span>svg</span>.
        Nesses casos o botão é um cartão de arquivo mesmo sem ``.svg`` no título.
        """
        messages = self._assistant_messages()
        if not messages.count():
            return [], []
        message = messages.nth(messages.count() - 1)
        configured = self.cfg.get("selectors", {}).get("attachments", [])
        selectors = list(configured) + [
            "a[download]", "a[href*='.svg' i]", "a[href*='.json' i]", "a[href*='.html' i]",
            "a[href*='download' i]", "a[href*='attachment' i]", "a[href*='file' i]",
            "button[aria-label*='download' i]", "button[aria-label*='baixar' i]",
            "button[title*='download' i]", "button[title*='baixar' i]",
            "[role='button'][aria-label*='download' i]", "[role='button'][aria-label*='baixar' i]",
            "[data-testid*='download' i]", "[data-testid*='attachment' i]", "[data-testid*='file' i]",
            "button:has-text('Baixar')", "button:has-text('Download')",
            "[role='button']:has-text('Baixar')", "[role='button']:has-text('Download')",
            "a:has-text('.svg')", "button:has-text('.svg')", "[role='button']:has-text('.svg')",
            "a:has-text('.json')", "button:has-text('.json')", "[role='button']:has-text('.json')",
            # Cartões MyHub: título e tipo (svg/json) aparecem em spans diferentes.
            "button", "[role='button']",
        ]
        candidates, diagnostics = [], []
        seen_elements: set[str] = set()
        try:
            locs = message.locator(", ".join(selectors))
            for i in range(min(locs.count(), 96)):
                loc = locs.nth(i)
                if not loc.is_visible():
                    continue
                info = loc.evaluate(r"""el => {
                    const norm = value => (value || '').replace(/\s+/g, ' ').trim();
                    const text = norm(el.innerText || el.textContent || '');
                    const parentText = norm(el.parentElement?.innerText || '');
                    const spans = [...el.querySelectorAll('span')].map(node => norm(node.innerText || node.textContent || ''));
                    const fileType = spans.find(value => /^(svg|json|xml|html|htm)$/i.test(value)) || '';
                    const combined = [text, el.getAttribute('aria-label') || '', el.getAttribute('title') || ''].join(' ');
                    const match = combined.match(/[^\s"'<>]+\.(?:svg|json|xml)/i);
                    const titleSpan = spans.find(value => value && !/^(svg|json|xml|html|htm)$/i.test(value)) || '';
                    const versionBadge = spans.find(value => /^v\d+$/i.test(value)) || '';
                    const versionMatch = (versionBadge || text).match(/\bv(\d+)\b/i);
                    const version = versionMatch ? Number(versionMatch[1]) : null;
                    const isCurrent = spans.some(value => /^atual$/i.test(value)) ||
                      [...el.querySelectorAll('span')].some(node => /bg-emerald|text-emerald/i.test(String(node.className || '')));
                    const versionBaseTitle = norm(titleSpan
                      .replace(/\s*v\d+(?:\s*atual)?$/i, '')
                      .replace(/\s*atual$/i, ''));
                    return {
                        tag: el.tagName.toLowerCase(), href: el.getAttribute('href') || '',
                        download: el.getAttribute('download') || '',
                        aria: el.getAttribute('aria-label') || '', title: el.getAttribute('title') || '',
                        text: text.slice(0,240), parentText: parentText.slice(0,240),
                        filename: match ? match[0] : '',
                        cardTitle: versionBaseTitle || titleSpan || norm(el.getAttribute('title') || ''),
                        versionBaseTitle: versionBaseTitle,
                        cardVersion: version,
                        isCurrent: !!isCurrent,
                        fileType: fileType.toLowerCase(),
                        testid: el.getAttribute('data-testid') || '',
                        cls: (typeof el.className === 'string' ? el.className : '').slice(0,180),
                        insideCodeBlock: !!el.closest('[data-streamdown="code-block"]')
                    };
                }""")
                # Evita elementos duplicados vindos de seletores sobrepostos.
                element_key = str(loc.evaluate("el => el.tagName + '|' + (el.getAttribute('data-testid') || '') + '|' + (el.innerText || '').slice(0,160) + '|' + (el.outerHTML || '').slice(0,180)"))
                if element_key in seen_elements:
                    continue
                seen_elements.add(element_key)

                # Os botões internos de baixar/copiar code blocks não são anexos.
                if info.get("insideCodeBlock"):
                    continue
                safe_info = dict(info)
                raw_href = str(info.get("href") or "")
                if raw_href:
                    parsed_href = urlparse(raw_href)
                    safe_info["href"] = (
                        f"{parsed_href.scheme}://{parsed_href.netloc}{parsed_href.path}"
                        if parsed_href.scheme else parsed_href.path
                    )
                label = " ".join(str(info.get(k, "")) for k in (
                    "href", "download", "aria", "title", "text", "parentText", "testid", "cls"
                )).lower()
                file_type = str(info.get("fileType") or "").lower()
                looks_like_file = (
                    bool(info.get("filename"))
                    or file_type in {"svg", "json", "xml", "html", "htm"}
                    or any(x in label for x in (
                        "download", "baixar", "arquivo", "anexo", "attachment", "file"
                    ))
                )
                # Registra somente candidatos/controles potencialmente relevantes; os
                # spans de tipo isolados nunca são candidatos pois não são botões/links.
                if looks_like_file:
                    diagnostics.append(safe_info)
                    candidates.append((loc, info))
        except Exception:
            logging.exception("Falha ao enumerar elementos de anexo da última mensagem")
        if not diagnostics:
            try:
                excerpt = message.inner_html()[:12000]
                diagnostics.append({"kind": "assistant_message_dom_excerpt", "html_excerpt": excerpt})
            except Exception:
                pass
        return candidates, diagnostics

    @staticmethod
    def _sniff_extension(path: Path, fallback: str) -> str:
        """Identifica SVG/JSON pelo conteúdo, não apenas pelo nome sugerido no download."""
        try:
            raw = path.read_bytes()[:2 * 1024 * 1024]
            sample = raw.decode("utf-8-sig", errors="replace").lstrip("\ufeff \r\n\t")
            # Um SVG válido pode começar por declaração XML ou comentário.
            if re.search(r"<!doctype\s+html|<html\b", sample[:20000], re.I):
                return ".html"
            if re.search(r"<svg\b", sample[:20000], re.I):
                try:
                    root = ET.fromstring(raw.decode("utf-8-sig", errors="strict"))
                    if root.tag.rsplit("}", 1)[-1].lower() == "svg":
                        return ".svg"
                except Exception:
                    return ".invalid-svg"
            try:
                value = json.loads(raw.decode("utf-8-sig", errors="strict"))
                if isinstance(value, (dict, list)):
                    return ".json"
            except Exception:
                pass
        except Exception:
            pass
        return fallback

    @staticmethod
    def _validate_download(path: Path, extension: str) -> tuple[bool, str]:
        """Não deixa arquivo HTML/erro do servidor passar por SVG/JSON."""
        try:
            if extension in {".html", ".htm"}:
                text = path.read_text(encoding="utf-8-sig")
                if not re.search(r"<!doctype\s+html|<html\b", text, re.I) or not re.search(r"</html>\s*$", text, re.I):
                    return False, "documento HTML incompleto"
                if text.lower().count("<script") > text.lower().count("</script>"):
                    return False, "blocos script HTML desbalanceados"
                return True, "documento HTML completo; execução não testada"
            if extension == ".svg":
                root = ET.parse(path).getroot()
                if root.tag.rsplit("}", 1)[-1].lower() != "svg":
                    return False, "raiz XML não é <svg>"
                return True, "SVG/XML bem-formado"
            if extension == ".json":
                value = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(value, (dict, list)):
                    return False, "JSON não contém objeto ou lista"
                return True, "JSON válido"
        except Exception as exc:
            return False, f"arquivo incompleto/inválido: {exc}"
        return False, "extensão não reconhecida"

    def _save_href_content(self, href: str, destination: Path) -> bool:
        if not href:
            return False
        try:
            if href.startswith("data:"):
                header, payload = href.split(",", 1)
                data = base64.b64decode(payload) if ";base64" in header else unquote_to_bytes(payload)
                destination.write_bytes(data)
                return destination.is_file() and destination.stat().st_size > 0
            if href.startswith("blob:"):
                text = self.page.evaluate("async url => await (await fetch(url)).text()", href)
                if text:
                    destination.write_text(text, encoding="utf-8")
                    return True
            parsed = urlparse(href)
            if not parsed.scheme and href.startswith("/"):
                base = urlparse(self.page.url)
                href = f"{base.scheme}://{base.netloc}{href}"
                parsed = urlparse(href)
            if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.hostname.endswith("myhub.ia.br"):
                response = self.page.request.get(href, timeout=10000)
                if response.ok:
                    destination.write_bytes(response.body())
                    return destination.stat().st_size > 0
        except Exception:
            logging.exception("Não foi possível ler o link de anexo diretamente")
        return False

    @staticmethod
    def _complete_svg_candidates(text: str) -> list[str]:
        """Extrai apenas SVGs completos e XML bem-formados de um texto."""
        found: list[str] = []
        for match in re.finditer(r"<svg\b[\s\S]*?</svg\s*>", text or "", re.I):
            candidate = match.group(0).strip()
            try:
                root = ET.fromstring(candidate)
                if root.tag.rsplit("}", 1)[-1].lower() == "svg":
                    found.append(candidate)
            except ET.ParseError:
                continue
        return found

    @classmethod
    def _has_valid_inline_svg(cls, capture: dict[str, Any]) -> bool:
        sources = [str(capture.get("text", ""))]
        sources.extend(str(block.get("content", "")) for block in capture.get("code_blocks", []))
        return any(cls._complete_svg_candidates(source) for source in sources)

    @staticmethod
    def _has_valid_inline_json(capture: dict[str, Any]) -> bool:
        candidates = [str(block.get("content", "")) for block in capture.get("code_blocks", [])]
        text = str(capture.get("text", ""))
        if text:
            candidates.append(text)
        decoder = json.JSONDecoder()
        for candidate in candidates:
            candidate = candidate.strip().strip("`").strip()
            try:
                value = json.loads(candidate)
                if isinstance(value, (dict, list)):
                    return True
            except Exception:
                pass
            for index, char in enumerate(candidate):
                if char != "{":
                    continue
                try:
                    value, _ = decoder.raw_decode(candidate[index:])
                    if isinstance(value, (dict, list)):
                        return True
                except Exception:
                    continue
        return False

    @classmethod
    def _inline_svg_entries(cls, capture: dict[str, Any]) -> list[dict[str, str]]:
        """Lista SVGs íntegros já presentes em code blocks ou no texto da resposta."""
        entries: list[dict[str, str]] = []
        seen: set[str] = set()
        for block in capture.get("code_blocks", []) or []:
            content = str(block.get("content", ""))
            for svg in cls._complete_svg_candidates(content):
                try:
                    canonical = ET.canonicalize(xml_data=svg, strip_text=True)
                except Exception:
                    canonical = svg.strip()
                digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                if digest in seen:
                    continue
                seen.add(digest)
                filename = str(block.get("filename") or cls._infer_svg_filename(svg) or "")
                entries.append({"filename": filename, "content": svg, "digest": digest})
        for svg in cls._complete_svg_candidates(str(capture.get("text", ""))):
            try:
                canonical = ET.canonicalize(xml_data=svg, strip_text=True)
            except Exception:
                canonical = svg.strip()
            digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            entries.append({"filename": cls._infer_svg_filename(svg), "content": svg, "digest": digest})
        return entries

    @staticmethod
    def _expected_filenames_from_prompt(prompt: str | None) -> list[str]:
        """Lê nomes explícitos em instruções da Fábrica (ARQUIVO 1: x.svg)."""
        names: list[str] = []
        for match in re.finditer(
            r"(?im)^\s*(?:ARQUIVO\s+\d+\s*:\s*|NOME\s+DO\s+ARQUIVO\s*:\s*)([^\r\n]*?\.(?:svg|json))\b",
            str(prompt or ""),
        ):
            name = Path(match.group(1).strip().strip('"\'' )).name
            if name and name.lower() not in {x.lower() for x in names}:
                names.append(name)
        return names

    @classmethod
    def _inline_svg_covers_request(cls, capture: dict[str, Any], prompt: str | None) -> bool:
        entries = cls._inline_svg_entries(capture)
        if not entries:
            return False
        requested = cls._expected_filenames_from_prompt(prompt)
        if not requested:
            # Sem nomes explícitos, só concluímos pelo inline quando a mensagem não
            # sinaliza cartões/anexos adicionais que também precisariam ser lidos.
            return len(entries) >= 1 and not bool(capture.get("has_attachment"))
        available = set()
        for item in entries:
            name = str(item.get("filename") or "")
            if name:
                available.add(Path(name).stem.casefold())
            inferred = cls._infer_svg_filename(item.get("content", ""))
            if inferred:
                available.add(Path(inferred).stem.casefold())
        wanted = {Path(name).stem.casefold() for name in requested}
        if wanted.issubset(available):
            return True
        # Só usamos a quantidade como fallback quando nenhum bloco trouxe nome
        # explícito nem ID interno. Havendo identificadores, não presumimos que
        # dois desenhos quaisquer correspondam aos dois recursos solicitados.
        all_unnamed = all(
            not str(item.get("filename") or "").strip()
            and not cls._infer_svg_filename(item.get("content", ""))
            for item in entries
        )
        return all_unnamed and len(entries) >= len(requested)

    def _capture_svg_preview(self, locator, info: dict[str, Any], destination: Path,
                             *, filename: str, index: int) -> tuple[bool, str]:
        """Abre cartão SVG e extrai seu srcdoc, mesmo quando o título não tem .svg."""
        try:
            locator.click(timeout=5000)
        except Exception as exc:
            return False, f"não foi possível abrir o preview: {exc}"

        card_title = str(info.get("cardTitle") or info.get("title") or "").strip()
        expected_title = card_title or Path(filename).stem
        deadline = time.monotonic() + float(self.cfg.get("timeouts", {}).get("preview_seconds", 2.5))
        last_error = "painel iframe ainda não apareceu"
        while time.monotonic() < deadline:
            try:
                frames = self.page.locator("iframe[srcdoc], iframe[title]")
                for frame_index in range(frames.count() - 1, -1, -1):
                    frame = frames.nth(frame_index)
                    if not frame.is_visible():
                        continue
                    title = str(frame.get_attribute("title") or "").strip()
                    if title and expected_title:
                        # O título do preview pode ser o nome amigável sem extensão,
                        # ou o filename literal nas versões antigas do MyHub.
                        accepted_titles = {
                            expected_title.casefold(),
                            Path(filename).name.casefold(),
                            Path(filename).stem.casefold(),
                        }
                        if title.casefold() not in accepted_titles:
                            continue
                    srcdoc = str(frame.get_attribute("srcdoc") or "")
                    svg = self._extract_svg_from_srcdoc(srcdoc)
                    if not svg:
                        # Fallback para DOM interno quando srcdoc não está exposto.
                        try:
                            frame_title = (title or expected_title).replace(chr(92), "").replace(chr(34), "").replace(chr(39), "")
                            svg_locator = self.page.frame_locator(f'iframe[title="{frame_title}"]').locator("svg").first
                            if svg_locator.count():
                                raw_svg = svg_locator.evaluate("el => el.outerHTML")
                                candidates = self._complete_svg_candidates(raw_svg)
                                svg = max(candidates, key=len) if candidates else None
                        except Exception:
                            svg = None
                    if svg:
                        # Usa sempre o id interno do SVG como nome canônico quando
                        # existir; títulos legíveis do cartão servem apenas de fallback.
                        actual_name = self._infer_svg_filename(svg)
                        if not actual_name:
                            safe_title = re.sub(r"[^\w.-]+", "_", expected_title, flags=re.UNICODE).strip("._-")
                            actual_name = (safe_title[:110] or f"anexo_{index:02d}") + ".svg"
                        final_destination = destination.with_name(actual_name)
                        counter = 2
                        while final_destination.exists() and final_destination != destination:
                            final_destination = destination.with_name(f"{Path(actual_name).stem}_{counter}.svg")
                            counter += 1
                        final_destination.parent.mkdir(parents=True, exist_ok=True)
                        final_destination.write_text(svg, encoding="utf-8")
                        valid, message = self._validate_download(final_destination, ".svg")
                        if valid:
                            # Devolve o caminho definitivo ao chamador via info para
                            # que ele registre o nome baseado no id interno.
                            info["captured_filename"] = final_destination.name
                            info["captured_path"] = str(final_destination)
                            return True, message
                        final_destination.unlink(missing_ok=True)
                        last_error = message
            except Exception as exc:
                last_error = str(exc)
            self.page.wait_for_timeout(120)
        return False, last_error

    @staticmethod
    def _clean_myhub_html_preview(source: str) -> str:
        """Remove somente os scripts auxiliares injetados pelo preview do Canvas."""
        html = str(source or "").strip()
        # O Canvas injeta o Tailwind remoto e um bootstrap de sincronização do iframe.
        html = re.sub(r"<script\b[^>]*src=[\"']https?://myhub\.ia\.br/canvas-vendor/tailwind\.js[\"'][^>]*>\s*</script>", "", html, flags=re.I)
        def remove_canvas_bootstrap(match):
            block = match.group(0)
            return "" if ("canvasSyncFormState" in block or "canvas-frame-ready" in block or "canvas-request-dom" in block) else block
        html = re.sub(r"<script\b[^>]*>[\s\S]*?</script\s*>", remove_canvas_bootstrap, html, flags=re.I)
        return html.strip() + "\n"

    def _capture_html_preview(self, locator, info: dict[str, Any], destination: Path,
                              *, filename: str, index: int) -> tuple[bool, str]:
        """Abre o cartão HTML do MyHub e recupera o documento pelo iframe srcdoc."""
        try:
            locator.click(timeout=5000)
        except Exception as exc:
            return False, f"não foi possível abrir o preview HTML: {exc}"
        card_title = str(info.get("cardTitle") or info.get("title") or "").strip()
        deadline = time.monotonic() + float(self.cfg.get("timeouts", {}).get("preview_seconds", 5))
        last_error = "iframe srcdoc do artefato HTML não apareceu"
        while time.monotonic() < deadline:
            try:
                frames = self.page.locator("iframe[srcdoc], iframe[title]")
                for frame_index in range(frames.count() - 1, -1, -1):
                    frame = frames.nth(frame_index)
                    if not frame.is_visible():
                        continue
                    title = str(frame.get_attribute("title") or "").strip()
                    if title and card_title and title.casefold() not in {card_title.casefold(), filename.casefold(), Path(filename).stem.casefold()}:
                        continue
                    srcdoc = str(frame.get_attribute("srcdoc") or "")
                    if not srcdoc:
                        continue
                    cleaned = self._clean_myhub_html_preview(srcdoc)
                    if not re.search(r"<!doctype\s+html|<html\b", cleaned, re.I):
                        last_error = "srcdoc não contém um documento HTML completo"
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(cleaned, encoding="utf-8")
                    valid, message = self._validate_download(destination, ".html")
                    if valid:
                        info["captured_filename"] = destination.name
                        info["captured_path"] = str(destination)
                        return True, message
                    destination.unlink(missing_ok=True)
                    last_error = message
            except Exception as exc:
                last_error = str(exc)
            self.page.wait_for_timeout(150)
        return False, last_error

    @staticmethod
    def _safe_download_name(value: str, fallback: str) -> str:
        name = Path(str(value or "").strip().strip('"\'')).name
        name = re.sub(r"[^\w. -]+", "_", name, flags=re.UNICODE).strip(" .")
        return (name[:120] if name else fallback)

    @staticmethod
    def _svg_file_name_from_path(path: Path, prompt: str | None = None) -> str:
        """Prefere o nome pedido no prompt quando o id interno do SVG coincide."""
        try:
            root = ET.parse(path).getroot()
            internal_id = str(root.attrib.get("id") or "").strip()
            if internal_id:
                safe_id = re.sub(r"[^\w.-]+", "_", internal_id, flags=re.UNICODE).strip("._-")
                if safe_id:
                    requested = MyHubBrowser._expected_filenames_from_prompt(prompt)
                    for name in requested:
                        if Path(name).stem.casefold() == safe_id.casefold():
                            return name
                    return safe_id[:110] + ".svg"
        except Exception:
            pass
        return path.name if path.suffix.lower() == ".svg" else path.stem + ".svg"

    def _download_code_block_files(self, scope, expected: set[str], download_dir: Path,
                                   *, prompt: str | None = None, source: str = "myhub_code_block_download",
                                   force_all: bool = False) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        """Usa o botão Download do próprio bloco quando o texto DOM veio truncado.\n\n        O syntax highlighter do MyHub pode interpretar tags SVG como elementos HTML/SVG\n        e apagá-las do textContent. O download do bloco preserva o arquivo original.\n        """
        saved: list[dict[str, str]] = []
        diagnostics: list[dict[str, Any]] = []
        try:
            blocks = scope.locator('[data-streamdown="code-block"]')
            for index in range(blocks.count()):
                block = blocks.nth(index)
                language = str(block.get_attribute("data-language") or "").strip().lower()
                filename = self._filename_from_code_element(block)
                ext = Path(filename).suffix.lower() if filename else ""
                if ext not in expected:
                    if language == "html" and ".html" in expected:
                        ext = ".html"
                    elif language == "svg" and ".svg" in expected:
                        ext = ".svg"
                    elif language == "json" and ".json" in expected:
                        ext = ".json"
                    elif language == "xml" and ".svg" in expected:
                        # Painel CODE - XML usado pelo MyHub para exibir um arquivo SVG.
                        ext = ".svg"
                    else:
                        continue
                button = block.locator(
                    '[data-streamdown="code-block-download-button"], '
                    'button[aria-label*="Download file" i], button[aria-label*="Baixar arquivo" i]'
                ).first
                if not button.count() or not button.is_visible():
                    continue
                fallback_name = filename or f"codigo_{index + 1:02d}{ext}"
                try:
                    timeout_ms = int(self.cfg.get("timeouts", {}).get("download_event_ms", 7000))
                    with self.page.expect_download(timeout=timeout_ms) as download_info:
                        button.click(timeout=5000)
                    download = download_info.value
                    suggested = self._safe_download_name(download.suggested_filename or fallback_name, fallback_name)
                    if Path(suggested).suffix.lower() not in {".svg", ".json", ".xml", ".html", ".htm", ".bin"}:
                        suggested = fallback_name
                    download_dir.mkdir(parents=True, exist_ok=True)
                    destination = download_dir / suggested
                    counter = 2
                    while destination.exists():
                        destination = download_dir / f"{Path(suggested).stem}_{counter}{Path(suggested).suffix}"
                        counter += 1
                    download.save_as(str(destination))
                    actual_ext = self._sniff_extension(destination, ext or ".bin")
                    if actual_ext not in expected or actual_ext not in {".svg", ".json"}:
                        diagnostics.append({"code_block_download": index + 1, "result": "invalid_extension",
                                            "filename": destination.name, "detected_extension": actual_ext})
                        destination.unlink(missing_ok=True)
                        continue
                    valid, validation = self._validate_download(destination, actual_ext)
                    if not valid:
                        diagnostics.append({"code_block_download": index + 1, "result": "invalid_file",
                                            "filename": destination.name, "validation": validation})
                        destination.unlink(missing_ok=True)
                        continue
                    if actual_ext == ".svg":
                        canonical_name = self._svg_file_name_from_path(destination, prompt)
                        final_path = destination.with_name(canonical_name)
                    else:
                        final_path = destination.with_suffix(actual_ext)
                    if final_path != destination:
                        counter = 2
                        while final_path.exists():
                            final_path = final_path.with_name(f"{final_path.stem}_{counter}{final_path.suffix}")
                            counter += 1
                        destination.replace(final_path)
                    saved.append({"filename": final_path.name, "path": str(final_path),
                                  "source": source, "url": ""})
                    diagnostics.append({"code_block_download": index + 1, "result": "downloaded",
                                        "filename": final_path.name, "detected_extension": actual_ext,
                                        "validation": validation})
                    logging.info("Arquivo recuperado pelo botão Download do code block: %s", final_path.name)
                    if not force_all and len({Path(item["filename"]).suffix.lower() for item in saved}) >= len(expected):
                        break
                except PlaywrightTimeoutError as exc:
                    diagnostics.append({"code_block_download": index + 1, "result": "download_timeout",
                                        "filename": fallback_name, "error": str(exc)[:500]})
                except Exception as exc:
                    diagnostics.append({"code_block_download": index + 1, "result": "download_failed",
                                        "filename": fallback_name, "error": str(exc)[:500]})
        except Exception as exc:
            diagnostics.append({"code_block_download": "scan", "result": "scan_failed", "error": str(exc)[:500]})
        return saved, diagnostics

    def _cleanup_generation_tabs(self, original_pages: set[Any], original_url: str) -> None:
        """Fecha popups de geração de imagens e restaura o chat se houve redirecionamento."""
        try:
            if self.context:
                for page in list(self.context.pages):
                    if page is not self.page and page not in original_pages:
                        try:
                            logging.info("Fechando aba auxiliar aberta durante geração: %s", page.url)
                            page.close()
                        except Exception:
                            pass
        except Exception:
            logging.debug("Não foi possível enumerar abas auxiliares do MyHub.")
        try:
            old = urlparse(original_url)
            current = urlparse(self.page.url)
            if (old.netloc.endswith("myhub.ia.br") and re.match(r"^/chat(?:/|$)", old.path)
                    and current.netloc.endswith("myhub.ia.br")
                    and re.search(r"image|imagem|gerac|generation", current.path, re.I)):
                logging.warning("MyHub desviou para geração de imagens; retornando ao chat original.")
                self.page.goto(original_url, wait_until="domcontentloaded")
                self.page.wait_for_timeout(500)
        except Exception:
            logging.exception("Falha ao retornar ao chat após redirecionamento de imagens.")

    @staticmethod
    def _select_latest_version_candidates(candidates):
        """Keeps only the current/latest version of each versioned MyHub card.

        MyHub can leave v1 and v2 cards visible in the same assistant message.
        If one is explicitly marked "Atual", it wins; otherwise the highest
        numeric version wins. Different card titles remain independent files.
        """
        groups: dict[tuple[str, str], list[tuple[int, Any, dict[str, Any]]]] = {}
        passthrough = []
        for position, (locator, original_info) in enumerate(candidates):
            info = dict(original_info)
            version = info.get("cardVersion")
            try:
                version = int(version) if version is not None else None
            except (TypeError, ValueError):
                version = None
            base = str(info.get("versionBaseTitle") or info.get("cardTitle") or "").strip()
            if version is None or not base:
                passthrough.append((position, locator, info))
                continue
            file_type = str(info.get("fileType") or Path(str(info.get("filename") or "")).suffix).lower()
            key = (re.sub(r"\s+", " ", base).casefold(), file_type)
            groups.setdefault(key, []).append((position, locator, info))

        kept = list(passthrough)
        skipped: list[dict[str, Any]] = []
        for key, group in groups.items():
            if len(group) == 1:
                kept.append(group[0])
                continue
            current = [item for item in group if bool(item[2].get("isCurrent"))]
            pool = current or group
            max_version = max(int(item[2].get("cardVersion") or 0) for item in pool)
            winners = [item for item in pool if int(item[2].get("cardVersion") or 0) == max_version]
            # Se a UI expuser mais de um candidato empatado como Atual, mantém
            # apenas o último da lista (que normalmente é o card visual mais recente).
            winner = winners[-1]
            kept.append(winner)
            for item in group:
                if item is winner:
                    continue
                info = item[2]
                skipped.append({
                    "title": info.get("cardTitle", ""),
                    "version": info.get("cardVersion"),
                    "current": bool(info.get("isCurrent")),
                    "selected_version": winner[2].get("cardVersion"),
                    "result": "stale_version_skipped",
                })
        kept.sort(key=lambda item: item[0])
        return [(locator, info) for _position, locator, info in kept], skipped

    def _collect_downloads(self, expected_outputs: list[str] | None, download_dir: Path,
                           capture: dict[str, Any], *, force_all: bool = False,
                           prompt: str | None = None) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        expected = self._expected_extensions(expected_outputs)
        if not expected:
            return [], []
        inline_svgs = self._inline_svg_entries(capture)
        has_valid_svg = bool(inline_svgs)
        has_valid_json = self._has_valid_inline_json(capture)
        missing = {ext for ext in expected if not (
            (ext == ".svg" and has_valid_svg)
            or (ext == ".json" and has_valid_json)
        )}

        # Em lotes, a IA pode devolver todos os arquivos como blocos de código.
        # Se os SVGs pedidos já estão íntegros no DOM, não abrimos cartões nem
        # esperamos por downloads que não existem (economiza vários segundos por lote).
        if force_all and ".svg" in expected and self._inline_svg_covers_request(capture, prompt):
            return [], [{"capture": "inline_complete", "svg_count": len(inline_svgs),
                         "message": "todos os SVGs solicitados já estavam nos blocos de código"}]
        if not force_all and not missing:
            return [], []

        download_dir.mkdir(parents=True, exist_ok=True)
        diagnostics: list[dict[str, Any]] = []
        # Primeiro tenta os botões Download que ficam dentro dos próprios blocos.
        # Isso recupera SVGs cujo textContent foi truncado pelo parser HTML do browser.
        code_saved, code_diagnostics = self._download_code_block_files(
            self.page, expected, download_dir, prompt=prompt, force_all=force_all
        )
        saved: list[dict[str, str]] = list(code_saved)
        diagnostics.extend({"code_block": item} for item in code_diagnostics)
        downloaded_exts = {Path(item["filename"]).suffix.lower() for item in saved}
        missing.difference_update(downloaded_exts)
        if not force_all and not missing:
            return saved, diagnostics
        if force_all and saved:
            requested_names = {Path(name).stem.casefold() for name in self._expected_filenames_from_prompt(prompt)}
            downloaded_names = {Path(item["filename"]).stem.casefold() for item in saved if Path(item["filename"]).suffix.lower() == ".svg"}
            if requested_names and requested_names.issubset(downloaded_names):
                return saved, diagnostics + [{"capture": "code_block_downloads_complete", "count": len(saved)}]
        candidates, attachment_diagnostics = self._attachment_candidates()
        diagnostics.extend(attachment_diagnostics)
        candidates, skipped_versions = self._select_latest_version_candidates(candidates)
        diagnostics.extend({"version_selection": item} for item in skipped_versions)
        if skipped_versions:
            logging.info("MyHub: versões antigas ignoradas; mantendo somente versão atual/mais recente: %s", skipped_versions)
        if not candidates:
            # A resposta pode trazer cartões logo após o texto. Uma janela curta é
            # suficiente; não bloqueia 14–18 s quando o código inline já foi capturado.
            wait_seconds = 1.5 if inline_svgs else min(4.0, float(self.cfg.get("timeouts", {}).get("attachment_seconds", 4)))
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline and not candidates:
                self.page.wait_for_timeout(250)
                candidates, attachment_diagnostics = self._attachment_candidates()
                diagnostics.extend(attachment_diagnostics)
        if not candidates:
            return saved, diagnostics + ([{"capture": "no_attachment_cards", "inline_svg_count": len(inline_svgs)}])

        seen_files: set[str] = {str(item.get("digest")) for item in inline_svgs if item.get("digest")}
        attempts: list[dict[str, Any]] = []
        for index, (locator, info) in enumerate(candidates, start=1):
            label = " ".join(str(info.get(k, "")) for k in (
                "href", "download", "aria", "title", "text", "parentText"
            )).lower()
            filename_hint = str(info.get("filename") or "").strip()
            identified_ext = Path(filename_hint).suffix.lower() if filename_hint else None
            if not identified_ext:
                file_type = str(info.get("fileType") or "").lower()
                type_map = {"svg": ".svg", "json": ".json", "xml": ".xml", "html": ".html", "htm": ".html"}
                identified_ext = type_map.get(file_type) or next(
                    (ext for ext in sorted(expected) if ext[1:] in label), None
                )
            # O MyHub às vezes rotula um cartão SVG como XML (o painel CODE usa
            # a linguagem do editor, não a extensão real do arquivo).
            if identified_ext == ".xml" and ".svg" in expected:
                identified_ext = ".svg"
            if identified_ext and identified_ext not in expected:
                continue
            if identified_ext and identified_ext not in missing and not force_all:
                continue

            href = str(info.get("href") or "")
            file_name = filename_hint or str(info.get("download") or "")
            if not file_name:
                file_name = Path(urlparse(href).path).name if href else ""
            hint_ext = identified_ext or (
                next(iter(missing)) if len(missing) == 1
                else (next(iter(expected)) if len(expected) == 1 else ".bin")
            )
            if not file_name or Path(file_name).suffix.lower() not in {".svg", ".json", ".xml", ".html", ".htm", ".bin"}:
                # Nome provisório: o preview normalmente revela o id interno e
                # substituiremos este nome pelo id após extrair o XML completo.
                title_hint = str(info.get("cardTitle") or info.get("title") or "").strip()
                safe_title = re.sub(r"[^\w.-]+", "_", title_hint, flags=re.UNICODE).strip("._-")
                file_name = (safe_title[:100] if safe_title else f"anexo_{index:02d}") + hint_ext
            file_name = re.sub(r"[^\w. -]+", "_", Path(file_name).name, flags=re.UNICODE).strip(" .") or f"anexo_{index:02d}{hint_ext}"
            destination = download_dir / file_name
            counter = 2
            while destination.exists():
                destination = download_dir / f"{Path(file_name).stem}_{counter}{Path(file_name).suffix}"
                counter += 1

            # Os cartões apresentados pelo MyHub como botões com nome de arquivo
            # abrem um painel de preview com iframe/srcdoc; não disparam Download.
            card_type = str(info.get("fileType") or "").lower()
            is_html_preview = (card_type in {"html", "htm"} or Path(file_name).suffix.lower() in {".html", ".htm"})
            is_svg_preview = (card_type == "svg" or Path(file_name).suffix.lower() == ".svg")
            is_preview_card = (str(info.get("tag", "")).lower() == "button"
                               and (is_svg_preview or is_html_preview) and not href and not info.get("download"))
            if is_preview_card:
                if is_html_preview:
                    ok, validation_message = self._capture_html_preview(
                        locator, info, destination.with_suffix(".html"), filename=file_name, index=index
                    )
                else:
                    ok, validation_message = self._capture_svg_preview(
                        locator, info, destination, filename=file_name, index=index
                    )
                if ok:
                    captured_path = Path(str(info.get("captured_path") or destination))
                    captured_name = str(info.get("captured_filename") or captured_path.name)
                    # O destino pode ter mudado do título visível para o id da raiz SVG.
                    destination = captured_path
                    file_name = captured_name
                    try:
                        raw_content = destination.read_text(encoding="utf-8")
                        canonical = (ET.canonicalize(xml_data=raw_content, strip_text=True)
                                     if destination.suffix.lower() == ".svg" else re.sub(r"\s+", " ", raw_content).strip())
                    except Exception:
                        canonical = destination.read_text(encoding="utf-8").strip()
                    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    if digest in seen_files:
                        destination.unlink(missing_ok=True)
                        attempts.append({"candidate": index, "result": "duplicate", "filename": file_name,
                                         "source": "preview_iframe"})
                    else:
                        seen_files.add(digest)
                        saved.append({"filename": destination.name, "path": str(destination),
                                      "source": "myhub_preview", "url": ""})
                        captured_ext = destination.suffix.lower()
                        missing.discard(captured_ext)
                        attempts.append({"candidate": index, "result": "preview_captured",
                                         "filename": destination.name, "detected_extension": captured_ext,
                                         "validation": validation_message})
                        logging.info("Artefato do preview do MyHub capturado: %s", destination.name)
                else:
                    # Algumas versões do MyHub abrem um painel CODE - XML sem iframe.
                    # Captura o aside criado depois do clique e tenta o Download do bloco.
                    panel = self._code_panel_capture()
                    panel_blocks = panel.get("code_blocks", [])
                    if panel_blocks:
                        capture["code_blocks"] = self._merge_code_blocks(
                            capture.get("code_blocks", []), panel_blocks
                        )
                        capture["code_panel_used"] = True
                        capture["code_panel_title"] = panel.get("title", "")
                        asides = self.page.locator("aside")
                        panel_saved: list[dict[str, str]] = []
                        if asides.count():
                            panel_saved, panel_diag = self._download_code_block_files(
                                asides.last, expected, download_dir, prompt=prompt,
                                source="myhub_code_panel_download", force_all=force_all
                            )
                            diagnostics.extend({"code_panel_download": item} for item in panel_diag)
                        saved.extend(panel_saved)
                        downloaded_exts = {Path(item["filename"]).suffix.lower() for item in panel_saved}
                        missing.difference_update(downloaded_exts)
                        if any(Path(item["filename"]).suffix.lower() == ".svg" for item in panel_saved):
                            attempts.append({"candidate": index, "result": "code_panel_downloaded",
                                             "filenames": [item["filename"] for item in panel_saved]})
                        elif any(MyHubBrowser._complete_svg_candidates(str(block.get("content", "")))
                                 for block in panel_blocks):
                            attempts.append({"candidate": index, "result": "code_panel_captured",
                                             "title": panel.get("title", "")})
                        else:
                            attempts.append({"candidate": index, "result": "preview_and_code_panel_failed",
                                             "filename": file_name, "error": validation_message,
                                             "panel_title": panel.get("title", "")})
                    else:
                        attempts.append({"candidate": index, "result": "preview_failed",
                                         "filename": file_name, "error": validation_message})
                if not force_all and not missing:
                    break
                continue

            downloaded = False
            download_error = ""
            try:
                timeout_ms = int(self.cfg.get("timeouts", {}).get("download_event_ms", 6000))
                with self.page.expect_download(timeout=timeout_ms) as download_info:
                    locator.click(timeout=5000)
                download = download_info.value
                suggested = download.suggested_filename or file_name
                suggested = re.sub(r"[^\w. -]+", "_", Path(suggested).name, flags=re.UNICODE).strip(" .")
                if not suggested or Path(suggested).suffix.lower() not in {".svg", ".json", ".xml", ".html", ".htm", ".bin"}:
                    suggested = f"anexo_{index:02d}{hint_ext}"
                destination = download_dir / suggested
                counter = 2
                while destination.exists():
                    destination = download_dir / f"{Path(suggested).stem}_{counter}{Path(suggested).suffix}"
                    counter += 1
                download.save_as(str(destination))
                downloaded = destination.is_file() and destination.stat().st_size > 0
            except PlaywrightTimeoutError as exc:
                download_error = f"evento Download não ocorreu: {exc}"
                downloaded = self._save_href_content(href, destination)
            except Exception as exc:
                download_error = f"falha ao clicar/baixar: {exc}"
                logging.exception("Falha ao clicar/baixar anexo MyHub")
                downloaded = self._save_href_content(href, destination)

            if not downloaded or not destination.exists():
                attempts.append({"candidate": index, "result": "download_failed", "label": label[:180],
                                 "error": download_error or "nenhum arquivo foi salvo"})
                continue

            hinted_suffix = destination.suffix.lower()
            actual_ext = self._sniff_extension(destination, hinted_suffix or hint_ext)
            if actual_ext not in {".svg", ".json"}:
                attempts.append({"candidate": index, "result": "unsupported_or_invalid_file",
                                 "filename": destination.name, "detected_extension": actual_ext,
                                 "error": "o conteúdo baixado não pôde ser identificado como SVG ou JSON válido"})
                destination.unlink(missing_ok=True)
                continue
            valid, validation_message = self._validate_download(destination, actual_ext)
            if not valid:
                attempts.append({"candidate": index, "result": "invalid_file", "filename": destination.name,
                                 "detected_extension": actual_ext, "error": validation_message})
                destination.unlink(missing_ok=True)
                continue
            if destination.suffix.lower() != actual_ext:
                renamed = destination.with_suffix(actual_ext)
                if renamed.exists():
                    renamed = download_dir / f"{renamed.stem}_{counter}{renamed.suffix}"
                destination.replace(renamed)
                destination = renamed
            if actual_ext == ".svg":
                try:
                    canonical = ET.canonicalize(
                        xml_data=destination.read_text(encoding="utf-8-sig"), strip_text=True
                    )
                except Exception:
                    canonical = destination.read_text(encoding="utf-8-sig").strip()
                dedupe_key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            else:
                dedupe_key = hashlib.sha256(destination.read_bytes()).hexdigest()
            if dedupe_key in seen_files:
                attempts.append({"candidate": index, "result": "duplicate", "filename": destination.name})
                destination.unlink(missing_ok=True)
                continue
            seen_files.add(dedupe_key)
            saved.append({"filename": destination.name, "path": str(destination),
                          "source": "myhub_download", "url": href})
            missing.discard(actual_ext)
            attempts.append({"candidate": index, "result": "downloaded", "filename": destination.name,
                             "detected_extension": actual_ext, "validation": validation_message})
            logging.info("Anexo MyHub baixado e validado: %s (%s)", destination.name, actual_ext)
            if not missing and not force_all:
                break

        diagnostics.extend({"download_attempt": item} for item in attempts)
        return saved, diagnostics

    def _upload_input_files(self, files: list[str | Path] | None) -> list[str]:
        """Anexa arquivos locais ao chat atual usando o input de upload do MyHub.

        O Bridge nao tenta contornar a interface: usa input[type=file] exposto pela
        pagina ou seletores explicitamente configurados em config.json.
        """
        if not files:
            return []
        paths: list[str] = []
        allowed = {".md", ".txt", ".html", ".htm", ".json", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".webp"}
        total = 0
        for raw in files:
            path = Path(raw).expanduser().resolve()
            if not path.is_file():
                raise FileNotFoundError(f"Arquivo de referencia nao encontrado: {path}")
            if path.suffix.lower() not in allowed:
                raise ValueError(f"Tipo de arquivo nao permitido para referencia: {path.name}")
            size = path.stat().st_size
            if size > 12 * 1024 * 1024:
                raise ValueError(f"Arquivo de referencia excede 12 MB: {path.name}")
            total += size
            paths.append(str(path))
        if len(paths) > 10 or total > 30 * 1024 * 1024:
            raise ValueError("Limite de anexos excedido: maximo 10 arquivos e 30 MB por solicitacao.")

        selectors = self.cfg.get("selectors", {})
        candidates = list(selectors.get("file_input", [])) + ["input[type='file']"]
        locator = None
        for selector in candidates:
            try:
                item = self.page.locator(selector).first
                if item.count():
                    locator = item
                    break
            except Exception:
                continue
        if locator is None:
            attach_candidates = list(selectors.get("attach_button", [])) + [
                'button[aria-label*="anexar" i]', 'button[title*="anexar" i]',
                'button[aria-label*="attach" i]', 'button[title*="attach" i]',
                'button:has-text("Anexar")', 'button:has-text("Attach")',
            ]
            button = self.visible(attach_candidates)
            if button:
                button.click(timeout=5000)
                self.page.wait_for_timeout(250)
                for selector in candidates:
                    try:
                        item = self.page.locator(selector).first
                        if item.count():
                            locator = item
                            break
                    except Exception:
                        continue
        if locator is None:
            raise RuntimeError(
                "O MyHub nao apresentou input de upload. Configure selectors.file_input/attach_button "
                "em config.json apos identificar o controle de anexos da interface. Nenhum prompt foi enviado."
            )
        try:
            supports_multiple = locator.get_attribute("multiple") is not None
        except Exception:
            supports_multiple = False
        def wait_until_filename_is_visible(file_path: str, timeout_ms: int = 20000) -> None:
            """Confirma que o nome do arquivo apareceu na interface do chat.

            set_input_files() apenas preenche o input do navegador; isso nao prova
            que o MyHub concluiu o upload. Nao enviamos o prompt sem essa evidencia.
            """
            target = Path(file_path)
            deadline = time.monotonic() + timeout_ms / 1000
            last_text = ""
            while time.monotonic() < deadline:
                try:
                    last_text = self.page.locator("body").inner_text(timeout=1500)
                except Exception:
                    last_text = ""
                normalized = last_text.casefold()
                if target.name.casefold() in normalized or target.stem.casefold() in normalized:
                    return
                self.page.wait_for_timeout(300)
            raise RuntimeError(
                f"O navegador selecionou {target.name}, mas o MyHub nao confirmou o anexo "
                "na interface. O prompt NAO sera enviado. Verifique o controle de upload "
                "e configure selectors.file_input/attach_button se necessario."
            )

        if supports_multiple:
            locator.set_input_files(paths, timeout=15000)
            for file_path in paths:
                wait_until_filename_is_visible(file_path)
        else:
            # Inputs sem atributo multiple precisam ser processados um a um.
            # Aguarda cada nome aparecer antes de substituir a selecao do input.
            for file_path in paths:
                locator.set_input_files(file_path, timeout=15000)
                wait_until_filename_is_visible(file_path)
        logging.info("MyHub confirmou na interface os anexos: %s", ", ".join(Path(x).name for x in paths))
        return paths

    def send_and_collect_capture(self, prompt: str, *, expected_outputs: list[str] | None = None,
                                 download_dir: Path | None = None, force_all_downloads: bool = False,
                                 attachments: list[str | Path] | None = None) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt vazio.")

        original_url = self.page.url
        original_pages = set(self.context.pages) if self.context else {self.page}

        # Fecha um code pane anterior para que nunca confundamos o artefato
        # anterior com a saída da solicitação atual.
        try:
            close_button = self.page.locator(
                'aside button[aria-label="Fechar painel"], aside button[title="Fechar painel"]'
            ).last
            if close_button.count() and close_button.is_visible():
                close_button.click(timeout=1500)
                self.page.wait_for_timeout(150)
        except Exception:
            logging.debug("Não havia painel lateral anterior para fechar.")

        uploaded = self._upload_input_files(attachments)
        if uploaded:
            logging.info("%d referencia(s) preparada(s) para o prompt.", len(uploaded))

        box = self.composer()
        before_count = self._assistant_messages().count()
        previous = self.assistant_text()
        before_panel_signature = self._code_panel_capture().get("signature", "")
        try:
            box.fill(prompt)
        except Exception:
            box.click()
            self.page.keyboard.insert_text(prompt)

        send_candidates = self.cfg["selectors"].get("send_button", []) + [
            'button[aria-label*="Enviar" i]', 'button[title*="Enviar" i]',
            'button[aria-label*="Send" i]', 'button[type="submit"]',
            'button:has-text("Enviar")', 'button:has-text("Send")',
        ]
        button = self.visible(send_candidates)
        if button:
            # O MyHub pode manter Enviar desabilitado enquanto processa anexos.
            # Aguarda o estado habilitado em vez de pressionar Enter e inserir
            # acidentalmente uma quebra de linha no prompt.
            deadline_send = time.monotonic() + 30
            while time.monotonic() < deadline_send and not button.is_enabled():
                self.page.wait_for_timeout(300)
            if not button.is_enabled():
                raise RuntimeError(
                    "O prompt foi preenchido, mas o botao Enviar continuou desabilitado "
                    "por 30 segundos. A mensagem NAO foi enviada. Confira se os anexos "
                    "terminaram de carregar no MyHub."
                )
            button.click()
        elif self.cfg["send"].get("keyboard", "Enter") == "Control+Enter":
            box.press("Control+Enter")
        else:
            # Enter so e usado como fallback quando nenhum botao de envio foi
            # localizado; nunca quando o botao existe, mas esta desabilitado.
            box.press("Enter")

        logging.info("Acao de envio acionada; aguardando resposta do MyHub.")
        deadline = time.monotonic() + int(self.cfg["timeouts"]["response_seconds"])
        stable_seconds = float(self.cfg["timeouts"]["stable_seconds"])
        last_signature = ""
        stable_at: float | None = None
        seen_new_response = False
        capture: dict[str, Any] = {"text": "", "code_blocks": [], "has_attachment": False}
        panel_changed = False

        while time.monotonic() < deadline:
            self.page.wait_for_timeout(800)
            capture = self.assistant_capture()
            current = str(capture.get("text", "")).strip()
            current_count = self._assistant_messages().count()
            panel = capture.get("code_panel") or {}
            panel_signature = str(panel.get("signature", ""))
            panel_changed = bool(panel_signature and panel_signature != before_panel_signature)
            panel_blocks = panel.get("code_blocks", [])
            effective_blocks = self._merge_code_blocks(
                capture.get("code_blocks", []), panel_blocks if panel_changed else []
            )
            if current_count > before_count or (current and current != previous) or panel_changed:
                seen_new_response = True
            if seen_new_response and (current or effective_blocks or capture.get("has_attachment")):
                signature = "\n".join([
                    current,
                    *[str(item.get("language", "")) + "\n" + str(item.get("content", "")) for item in effective_blocks],
                    "[anexo]" if capture.get("has_attachment") else "",
                ]).strip() or "[resposta sem texto]"
                if signature == last_signature:
                    if stable_at is None:
                        stable_at = time.monotonic()
                else:
                    last_signature = signature
                    stable_at = None
                if (not self.generating() and stable_at is not None
                        and time.monotonic() - stable_at >= stable_seconds):
                    # Algumas respostas do MyHub exibem um resumo na conversa
                    # e montam o code pane lateral alguns segundos depois.
                    # Quando o resumo anuncia JSON/SVG, damos uma pequena janela
                    # extra para capturar o painel antes de finalizar o job.
                    announces_code = bool(re.search(r"\b(json|svg|code|codigo|arquivo)\b", current, re.I))
                    has_expected_payload = bool(effective_blocks or capture.get("has_attachment"))
                    grace = float(self.cfg.get("timeouts", {}).get("code_panel_grace_seconds", 5))
                    if announces_code and not has_expected_payload and time.monotonic() - stable_at < grace:
                        continue
                    expected_exts = self._expected_extensions(expected_outputs)
                    has_code_download = False
                    try:
                        has_code_download = bool(self.page.locator(
                            '[data-streamdown="code-block"] [data-streamdown="code-block-download-button"]'
                        ).count())
                    except Exception:
                        pass
                    has_valid_svg = self._has_valid_inline_svg({"text": current, "code_blocks": effective_blocks})
                    incomplete_svg = (".svg" in expected_exts and not has_valid_svg
                                      and bool(effective_blocks or capture.get("has_attachment") or announces_code))
                    artifact_grace = float(self.cfg.get("timeouts", {}).get("artifact_completion_grace_seconds", 15))
                    if incomplete_svg and time.monotonic() - stable_at < artifact_grace:
                        continue
                    # Modelos que "pensam"/leem anexos (ex.: MyHub Nitro) ficam parados sem texto novo e sem botao
                    # de parar; se o pedido espera HTML e ainda nao ha cartao nem bloco HTML, continua esperando.
                    has_html_payload = bool(capture.get("has_attachment")) or bool(re.search(r"<!doctype\s+html|<html\b", current, re.I)) or any(
                        str(item.get("language", "")).lower() in {"html", "htm"}
                        or re.search(r"<!doctype\s+html|<html\b", str(item.get("content", ""))[:20000], re.I)
                        for item in effective_blocks)
                    html_grace = float(self.cfg.get("timeouts", {}).get("html_completion_grace_seconds", 150))
                    if ".html" in expected_exts and not has_html_payload and time.monotonic() - stable_at < html_grace:
                        continue
                    break
        else:
            if not last_signature:
                raise PlaywrightTimeoutError(
                    "Tempo esgotado aguardando a resposta. Confira a janela do MyHub e os seletores."
                )

        capture = self.assistant_capture() or capture
        panel = capture.get("code_panel") or {}
        final_panel_signature = str(panel.get("signature", ""))
        panel_changed = bool(final_panel_signature and final_panel_signature != before_panel_signature)
        capture["code_blocks"] = self._merge_code_blocks(
            capture.get("code_blocks", []),
            panel.get("code_blocks", []) if panel_changed else [],
        )
        capture["code_panel_used"] = panel_changed
        if panel_changed:
            capture["code_panel_title"] = panel.get("title", "")

        if download_dir is not None and expected_outputs:
            attachments, diagnostics = self._collect_downloads(
                expected_outputs, Path(download_dir), capture, force_all=force_all_downloads, prompt=prompt,
            )
            capture["attachments"] = attachments
            capture["attachment_diagnostics"] = diagnostics
        else:
            capture["attachments"] = []
            capture["attachment_diagnostics"] = []

        # A recusa pode abrir a aba de Geração de Imagens. Fecha popups da solicitação
        # e, se houve navegação na própria aba, retorna à conversa original.
        self._cleanup_generation_tabs(original_pages, original_url)
        self.last_capture = capture
        return capture

    def send_and_collect(self, prompt: str) -> str:
        return str(self.send_and_collect_capture(prompt).get("text", ""))

    @property
    def current_url(self) -> str:
        return self.page.url if self.page else ""
