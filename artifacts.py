"""Grava respostas e normaliza artefatos sem executar conteúdo gerado."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

EXTENSIONS = {
    "json": ".json", "jsonc": ".json", "svg": ".svg", "xml": ".xml", "html": ".html", "htm": ".html",
    "css": ".css", "javascript": ".js", "js": ".js", "typescript": ".ts",
    "ts": ".ts", "python": ".py", "py": ".py", "bash": ".sh", "sh": ".sh",
    "bat": ".bat", "powershell": ".ps1", "ps1": ".ps1", "markdown": ".md",
    "md": ".md", "yaml": ".yaml", "yml": ".yaml", "text": ".txt", "txt": ".txt",
}


def safe_filename(name: str, fallback: str) -> str:
    name = Path(str(name).strip().strip('"\'' )).name
    name = re.sub(r"[^\w. -]+", "_", name, flags=re.UNICODE).strip(" .")
    return name[:120] or fallback


def _svg_filename_from_content(content: str) -> str:
    try:
        root = ET.fromstring(content.strip())
        if root.tag.rsplit("}", 1)[-1].lower() == "svg":
            internal_id = str(root.attrib.get("id") or "").strip()
            if internal_id:
                internal_id = re.sub(r"[^\w.-]+", "_", internal_id, flags=re.UNICODE).strip("._-")
                return internal_id[:110] + ".svg" if internal_id else ""
    except Exception:
        pass
    return ""


def _filename_from_block(block: dict[str, Any], index: int, language: str) -> str:
    explicit = str(block.get("filename") or "").strip()
    content = str(block.get("content", ""))
    if not explicit:
        match = re.search(r"(?im)^\s*(?:#|//|<!--)\s*(?:filename|file|arquivo)\s*:\s*([^\r\n>]+)", content[:500])
        if match:
            explicit = match.group(1).strip()
    if not explicit and language.lower() == "svg":
        explicit = _svg_filename_from_content(content)
    ext = EXTENSIONS.get(language.lower(), ".txt")
    fallback = f"artefato_{index:02d}{ext}"
    filename = safe_filename(explicit or fallback, fallback)
    if not Path(filename).suffix:
        filename += ext
    return filename


def _content_digest(content: str, language: str, filename: str) -> str:
    """Hash canônico: elimina diferenças de formatação entre preview e code block."""
    normalized = str(content or "").strip()
    suffix = Path(filename).suffix.lower()
    if str(language).lower() == "svg" or suffix == ".svg":
        try:
            normalized = ET.canonicalize(xml_data=normalized, strip_text=True)
        except Exception:
            pass
    elif str(language).lower() in {"json", "jsonc"} or suffix == ".json":
        try:
            normalized = json.dumps(json.loads(normalized), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except Exception:
            pass
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _validate_content(content: str, language: str, filename: str) -> tuple[bool | None, str, str]:
    """Valida conteúdo antes de gravar e normaliza extensão pelo conteúdo real."""
    lang = str(language or "text").lower()
    suffix = Path(filename).suffix.lower()
    stripped = str(content or "").strip()
    if not stripped:
        return False, "conteúdo vazio", suffix or EXTENSIONS.get(lang, ".txt")

    # Detecta SVG mesmo quando o modelo não rotulou corretamente o bloco.
    if lang == "svg" or suffix == ".svg" or re.search(r"<svg\b", stripped[:20000], re.I):
        try:
            root = ET.fromstring(stripped)
            if root.tag.rsplit("}", 1)[-1].lower() != "svg":
                raise ValueError("a raiz XML não é <svg>")
            return True, "XML/SVG bem-formado; renderização não testada", ".svg"
        except Exception as exc:
            return False, f"SVG/XML inválido ou incompleto: {exc}", ".svg"

    if lang in {"json", "jsonc"} or suffix == ".json":
        try:
            value = json.loads(stripped)
            if not isinstance(value, (dict, list)):
                raise ValueError("JSON não contém objeto ou lista")
            return True, "JSON válido", ".json"
        except Exception as exc:
            return False, f"JSON inválido ou incompleto: {exc}", ".json"

    if lang in {"html", "htm"} or suffix in {".html", ".htm"} or re.search(r"<!doctype\s+html|<html\b", stripped[:20000], re.I):
        if not re.search(r"<!doctype\s+html|<html\b", stripped, re.I) or not re.search(r"</html>\s*$", stripped, re.I):
            return False, "documento HTML incompleto (DOCTYPE/HTML de abertura ou fechamento ausente)", ".html"
        if stripped.lower().count("<script") > stripped.lower().count("</script>"):
            return False, "documento HTML com blocos script desbalanceados", ".html"
        return True, "documento HTML completo; execução não testada", ".html"

    if lang in {"python", "py"} or suffix == ".py":
        return None, "código Python salvo como dado; não executado", ".py"
    return None, "não foi aplicada validação específica", suffix or EXTENSIONS.get(lang, ".txt")



def _extract_json_document(text: str) -> str | None:
    """Extrai um documento JSON completo escrito diretamente na mensagem.

    A direção de arte do M1 pode chegar como texto normal (sem code block e
    sem cartão de anexo). Quando o job declara expected_outputs=["json"],
    a mensagem deve ser tratada como candidato a artefato estruturado.
    """
    source = str(text or "").strip().lstrip("\ufeff")
    if not source:
        return None
    decoder = json.JSONDecoder()
    found: list[tuple[int, str]] = []
    for index, char in enumerate(source):
        if char not in "[{":
            continue
        try:
            value, end = decoder.raw_decode(source[index:])
        except json.JSONDecodeError:
            continue
        if not isinstance(value, (dict, list)):
            continue
        fragment = source[index:index + end].strip()
        # Evita capturar pequenos exemplos JSON embutidos em uma explicação
        # quando há um objeto/lista maior que representa a resposta real.
        found.append((len(fragment), json.dumps(value, ensure_ascii=False, indent=2)))
    if not found:
        return None
    return max(found, key=lambda item: item[0])[1]


def _extract_json_sidecar(text: str) -> str | None:
    """Extrai JSON de animação solto após o SVG, sem exigir bloco de código.

    Só aceita objetos com chaves típicas do sidecar M1 para evitar salvar
    exemplos JSON ou trechos incidentais da conversa como artefatos.
    """
    source = str(text or "")
    marker = source.lower().rfind("</svg>")
    tail = source[marker + len("</svg>"):] if marker >= 0 else source
    decoder = json.JSONDecoder()
    for index, char in enumerate(tail):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(tail[index:])
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        keys = {str(key).strip().lower() for key in value}
        if keys.intersection({"partes", "animacoes", "animações", "pose_base", "camadas"}):
            return json.dumps(value, ensure_ascii=False, indent=2)
    return None

def validate_artifact(path: Path, language: str) -> dict[str, Any]:
    content = path.read_text(encoding="utf-8-sig")
    valid, validation, extension = _validate_content(content, language, path.name)
    return {"valid": valid, "validation": validation, "extension": extension}


def save_result(output_dir: Path, request: dict[str, Any], capture: dict[str, Any],
                *, provider: str, timestamp: str, chat_key: str,
                chat_url: str, selected_model: str | None) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    artifact_dir = output_dir / "artifacts"
    artifact_dir.mkdir(exist_ok=True)

    response_text = str(capture.get("text", "")).strip()
    (output_dir / "response.txt").write_text(response_text + "\n", encoding="utf-8")

    # Primeiro carrega todos os candidatos na memória. Os arquivos temporários de
    # preview/download também podem estar dentro de artifacts/, que será normalizada.
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for index, original in enumerate(capture.get("code_blocks", []) or [], start=1):
        block = dict(original)
        language = str(block.get("language") or "text").lower()
        content = str(block.get("content", "")).strip()
        filename = _filename_from_block(block, index, language)
        valid, validation, extension = _validate_content(content, language, filename)
        if valid is False:
            rejected.append({"filename": filename, "language": language, "source": block.get("source", "code_block"),
                             "valid": False, "validation": validation})
            continue
        if Path(filename).suffix.lower() != extension:
            filename = str(Path(filename).with_suffix(extension))
        named = bool(block.get("filename")) or bool(_svg_filename_from_content(content))
        source = str(block.get("source") or "code_block")
        candidates.append({
            "filename": filename, "language": language, "content": content,
            "source": source, "valid": valid, "validation": validation,
            "priority": 3 if named else 1,
        })

    # JSON pode chegar em dois formatos diferentes:
    # (1) sidecar M1 solto após </svg>; (2) documento principal de direção de
    # arte/roteiro como texto comum na mensagem, sem code block ou cartão.
    expected_outputs = {str(item).lower().lstrip(".") for item in (request.get("expected_outputs") or [])}
    wants_sidecar = bool(expected_outputs.intersection({"json_sidecar", "sidecar"}))
    wants_json_document = "json" in expected_outputs and not wants_sidecar
    if wants_sidecar:
        sidecar = _extract_json_sidecar(response_text)
        if sidecar:
            valid, validation, extension = _validate_content(sidecar, "json", "animacao_sidecar.json")
            if valid:
                candidates.append({
                    "filename": "animacao_sidecar.json", "language": "json",
                    "content": sidecar, "source": "assistant_message_loose_json",
                    "valid": True, "validation": validation, "priority": 3,
                })
    elif wants_json_document:
        document = _extract_json_document(response_text)
        if document:
            purpose = str(request.get("purpose") or "").casefold()
            metadata = request.get("metadata") if isinstance(request.get("metadata"), dict) else {}
            pipeline_stage = str(metadata.get("pipeline_stage") or "").casefold()
            if "direcao_arte" in purpose or "direcao_arte" in pipeline_stage or "direção de arte" in purpose:
                filename = "direcao_arte.json"
            elif "roteiro" in purpose or "roteiro" in pipeline_stage:
                filename = "roteiro_estruturado.json"
            else:
                filename = "resposta_estruturada.json"
            valid, validation, extension = _validate_content(document, "json", filename)
            if valid:
                candidates.append({
                    "filename": filename, "language": "json",
                    "content": document, "source": "assistant_message_loose_json_document",
                    "valid": True, "validation": validation, "priority": 2,
                })

    for index, attachment in enumerate(capture.get("attachments", []) or [], start=1):
        source_path = Path(str(attachment.get("path") or ""))
        if not source_path.is_file():
            rejected.append({"filename": attachment.get("filename") or source_path.name,
                             "source": attachment.get("source", "attachment"),
                             "valid": False, "validation": "arquivo temporário não encontrado"})
            continue
        try:
            content = source_path.read_text(encoding="utf-8-sig", errors="strict").strip()
        except Exception as exc:
            rejected.append({"filename": attachment.get("filename") or source_path.name,
                             "source": attachment.get("source", "attachment"),
                             "valid": False, "validation": f"não foi possível ler o arquivo: {exc}"})
            continue
        filename = safe_filename(attachment.get("filename") or source_path.name, f"anexo_{index:02d}{source_path.suffix or '.bin'}")
        language = source_path.suffix.lower().lstrip(".") or Path(filename).suffix.lower().lstrip(".") or "text"
        valid, validation, extension = _validate_content(content, language, filename)
        if valid is False:
            rejected.append({"filename": filename, "language": language,
                             "source": attachment.get("source", "attachment"),
                             "valid": False, "validation": validation})
            continue
        if Path(filename).suffix.lower() != extension:
            filename = str(Path(filename).with_suffix(extension))
        source = str(attachment.get("source") or "myhub_download")
        candidates.append({
            "filename": filename, "language": language, "content": content,
            "source": source, "valid": valid, "validation": validation,
            "priority": 5 if source == "myhub_preview" else 4,
        })

    # Deduplica conteúdo idêntico entre code blocks e anexos. Quando existem ambos,
    # mantém o nome dado pelo cartão/anexo, em vez de artefato_01.svg genérico.
    selected_by_digest: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        digest = _content_digest(candidate["content"], candidate["language"], candidate["filename"])
        candidate["sha256"] = digest
        existing = selected_by_digest.get(digest)
        if existing is None or int(candidate.get("priority", 0)) > int(existing.get("priority", 0)):
            selected_by_digest[digest] = candidate

    # O diretório é exclusivo desta resposta; remove temporários brutos para que
    # anexo_01.svg/artefato_01.svg não apareçam duplicados ao lado do arquivo final.
    for child in artifact_dir.iterdir():
        try:
            if child.is_file() or child.is_symlink():
                child.unlink()
            elif child.is_dir():
                shutil.rmtree(child)
        except OSError:
            pass

    artifacts: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for index, candidate in enumerate(selected_by_digest.values(), start=1):
        filename = safe_filename(candidate["filename"], f"artefato_{index:02d}.txt")
        stem, suffix = Path(filename).stem, Path(filename).suffix
        final_name = filename
        counter = 2
        while final_name.lower() in used_names:
            final_name = f"{stem}_{counter}{suffix}"
            counter += 1
        used_names.add(final_name.lower())
        path = artifact_dir / final_name
        path.write_text(candidate["content"], encoding="utf-8")
        artifacts.append({
            "filename": final_name,
            "language": candidate["language"],
            "path": str(Path("artifacts") / final_name),
            "source": candidate["source"],
            "valid": candidate["valid"],
            "validation": candidate["validation"],
            "sha256": candidate["sha256"],
            "size_bytes": path.stat().st_size,
        })

    result = {
        "success": True,
        "provider": provider,
        "timestamp": timestamp,
        "request": request,
        "chat": {"key": chat_key, "url": chat_url, "model": selected_model},
        "response": response_text,
        "code_blocks": capture.get("code_blocks", []),
        "code_panel_used": bool(capture.get("code_panel_used", False)),
        "code_panel_title": capture.get("code_panel_title", ""),
        "artifacts": artifacts,
        "rejected_artifacts": rejected,
        "attachment_diagnostics": capture.get("attachment_diagnostics", []),
        "notes": [
            "Arquivos gerados pela IA são tratados como dados; nenhum código foi executado.",
            "SVG foi validado como XML; a renderização visual não foi testada pelo Bridge.",
            "Conteúdos idênticos entre code blocks e anexos foram deduplicados.",
        ],
    }
    (output_dir / "response.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result
