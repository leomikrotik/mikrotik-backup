#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backup_mikrotik.py
==================

Backup automatizado e versionamento (Git) de configurações de roteadores
MikroTik RouterOS v6 e v7.

Fluxo por execução:
  1. Lê o inventário (routers.yaml) e as credenciais (.env / variáveis de ambiente).
  2. Conecta em paralelo (ThreadPoolExecutor) em cada roteador via SSH.
  3. Gera `/system backup save` e `/export file=...` no equipamento.
  4. Baixa o .backup e o .rsc via SFTP e remove os temporários da flash.
  5. Limpa a linha de data/hora do .rsc para evitar commits falsos.
  6. Versiona os .rsc com Git e extrai o diff (destacando firewall/rotas).
  7. Notifica falhas e alterações via Telegram.

Autor: Leonardo Vieira - SIXCORE - https://sixcore.com.br
"""
from __future__ import annotations

import argparse
import html
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import paramiko
    import requests
    import yaml
    from dotenv import load_dotenv
except ImportError as exc:  # pragma: no cover
    sys.stderr.write(
        f"Dependência ausente: {exc}.\n"
        "Ative o ambiente virtual e rode: pip install -r requirements.txt\n"
    )
    sys.exit(2)

__version__ = "1.0.0"
__author__ = "Leonardo Vieira - SIXCORE - https://sixcore.com.br"

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("mikrotik_backup")

# --------------------------------------------------------------------------- #
# Configuração padrão (pode ser sobrescrita na seção `settings` do routers.yaml)
# --------------------------------------------------------------------------- #
DEFAULT_SETTINGS: Dict[str, Any] = {
    "backup_dir": "backups",
    "log_file": "logs/backup.log",
    "max_workers": 5,
    "ssh_timeout": 20,           # conexão / banner / autenticação (s)
    "command_timeout": 180,      # tempo máximo de cada comando RouterOS (s)
    "file_wait_timeout": 90,     # espera pelo arquivo aparecer na flash (s)
    "remote_backup_name": "auto_backup",
    "remote_export_name": "auto_export",
    "export_show_sensitive": False,
    "export_extra_args": "",     # ex.: "terse"
    "backup_dont_encrypt": True,  # use false para RouterOS < 6.43
    "keep_binary_backups": 7,    # quantos .backup manter por roteador (0 = todos)
    "host_key_policy": "auto-add",  # auto-add | reject | warning
    "known_hosts_file": "known_hosts",
    "critical_sections": [
        "/ip firewall",
        "/ipv6 firewall",
        "/ip route",
        "/ipv6 route",
        "/routing",
        "/ip ipsec",
        "/interface wireguard",
        "/user",
        "/ip service",
        "/ppp secret",
    ],
    "diff_max_lines": 40,        # linhas de diff por roteador na mensagem
    "git": {
        "enabled": True,
        "author_name": "MikroTik Backup Bot",
        "author_email": "mikrotik-backup@localhost",
        "push": False,
        "remote": "origin",
        "branch": "",
    },
    "telegram": {
        "enabled": True,
        "notify_on_success": False,  # envia "tudo OK" mesmo sem mudanças
        "send_full_diff_file": True,  # anexa o diff completo como .diff
        "mask_secrets": True,         # mascara senhas/segredos no diff enviado
    },
}

VALID_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Linha de cabeçalho volátil do export, ex.:
#   v6: "# nov/30/2026 03:00:01 by RouterOS 6.49.10"
#   v7: "# 2026-11-30 03:00:01 by RouterOS 7.16.1"
EXPORT_TIMESTAMP_RE = re.compile(r"^#\s.*\bby RouterOS\b.*$")
ROS_ERROR_RE = re.compile(
    r"(failure:|bad command name|syntax error|expected end of command|"
    r"input does not match any value|no such item|invalid value|"
    r"not enough permissions|ambiguous value)",
    re.IGNORECASE,
)
SECRET_RE = re.compile(
    r"\b([\w-]*(?:password|secret|passphrase|pre-shared-key|private-key|"
    r"authentication-key|auth-key))=(\"(?:[^\"\\]|\\.)*\"|\S+)",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# Exceções
# --------------------------------------------------------------------------- #
class ConfigError(Exception):
    """Erro no inventário ou nas variáveis de ambiente."""


class CredentialError(Exception):
    """Credencial ausente para um roteador específico."""


class RouterCommandError(Exception):
    """O RouterOS retornou erro ao executar um comando."""


class RemoteFileError(Exception):
    """Arquivo esperado não foi gerado/encontrado no roteador."""


class GitError(Exception):
    """Falha ao executar um comando git."""


# --------------------------------------------------------------------------- #
# Modelos
# --------------------------------------------------------------------------- #
@dataclass
class Router:
    name: str
    host: str
    port: int = 22
    username: str = "admin"
    password_env: Optional[str] = None
    key_file: Optional[str] = None
    key_passphrase_env: Optional[str] = None
    backup_password_env: Optional[str] = None
    ros_version: str = "v7"
    export_show_sensitive: Optional[bool] = None
    export_extra_args: Optional[str] = None
    backup_dont_encrypt: Optional[bool] = None
    ssh_legacy_rsa: Optional[bool] = None
    enabled: bool = True

    @property
    def is_v7(self) -> bool:
        return self.ros_version == "v7"


@dataclass
class BackupResult:
    router: str
    host: str
    ok: bool
    duration: float = 0.0
    error_kind: str = ""
    error: str = ""
    rsc_path: Optional[Path] = None
    backup_path: Optional[Path] = None


@dataclass
class FileDiff:
    router: str
    path: str
    status: str  # A (novo), M (modificado), D (removido)
    added: int = 0
    removed: int = 0
    sections: Dict[str, List[str]] = field(default_factory=dict)


@dataclass
class GitReport:
    committed: bool
    commit_hash: str = ""
    files: List[FileDiff] = field(default_factory=list)
    raw_diff: str = ""


# --------------------------------------------------------------------------- #
# Carga de configuração
# --------------------------------------------------------------------------- #
def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(path: Path) -> Tuple[Dict[str, Any], List[Router]]:
    if not path.exists():
        raise ConfigError(f"Inventário não encontrado: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML inválido em {path}: {exc}") from exc

    settings = deep_merge(DEFAULT_SETTINGS, data.get("settings") or {})
    defaults = data.get("defaults") or {}
    raw_routers = data.get("routers") or []
    if not isinstance(raw_routers, list) or not raw_routers:
        raise ConfigError("Nenhum roteador definido em `routers:`.")

    allowed = set(Router.__dataclass_fields__)
    routers: List[Router] = []
    seen = set()
    for idx, item in enumerate(raw_routers, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"Roteador #{idx} inválido (esperado um mapa).")
        merged = {**defaults, **item}
        unknown = set(merged) - allowed
        if unknown:
            raise ConfigError(
                f"Roteador #{idx}: campos desconhecidos {sorted(unknown)}"
            )
        for required in ("name", "host"):
            if not merged.get(required):
                raise ConfigError(f"Roteador #{idx}: campo `{required}` é obrigatório.")
        name = str(merged["name"])
        if not VALID_NAME_RE.match(name):
            raise ConfigError(
                f"Nome inválido '{name}': use apenas letras, números, ponto, '-' ou '_'."
            )
        if name in seen:
            raise ConfigError(f"Nome de roteador duplicado: '{name}'.")
        seen.add(name)

        version = str(merged.get("ros_version", "v7")).lower().strip()
        if version in ("6", "7"):
            version = "v" + version
        if version not in ("v6", "v7"):
            raise ConfigError(f"{name}: ros_version deve ser v6 ou v7 (recebido '{version}').")
        merged["ros_version"] = version
        merged["port"] = int(merged.get("port", 22))
        merged["name"] = name
        merged["host"] = str(merged["host"])
        routers.append(Router(**merged))
    return settings, routers


def resolve_path(value: str) -> Path:
    p = Path(os.path.expanduser(value))
    return p if p.is_absolute() else BASE_DIR / p


def setup_logging(log_file: Path, verbose: bool) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    file_handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    # paramiko é muito verboso em INFO
    logging.getLogger("paramiko").setLevel(logging.DEBUG if verbose else logging.WARNING)


# --------------------------------------------------------------------------- #
# SSH / SFTP
# --------------------------------------------------------------------------- #
class TofuHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Trust-On-First-Use: aceita e grava a chave na primeira conexão (thread-safe).
    Em conexões seguintes, chave divergente gera BadHostKeyException."""

    _lock = threading.Lock()

    def __init__(self, known_hosts: Path):
        self.known_hosts = known_hosts

    def missing_host_key(self, client, hostname, key):  # noqa: D401
        client.get_host_keys().add(hostname, key.get_name(), key)
        entry = paramiko.hostkeys.HostKeyEntry([hostname], key)
        with self._lock:
            self.known_hosts.parent.mkdir(parents=True, exist_ok=True)
            with self.known_hosts.open("a", encoding="utf-8") as fh:
                fh.write(entry.to_line())
        log.warning("Nova host key registrada para %s (%s)", hostname, key.get_name())


def ros_quote(value: str) -> str:
    """Escapa uma string para uso entre aspas no terminal RouterOS."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'


class MikroTikBackup:
    """Executa o backup completo de um único roteador."""

    def __init__(self, router: Router, settings: Dict[str, Any], backup_root: Path):
        self.r = router
        self.s = settings
        self.dest = backup_root / router.name
        self.client: Optional[paramiko.SSHClient] = None
        self.sftp: Optional[paramiko.SFTPClient] = None

    # ---- conexão ---------------------------------------------------------- #
    def _credentials(self) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {}
        if self.r.key_file:
            key_path = Path(os.path.expanduser(self.r.key_file))
            if not key_path.exists():
                raise CredentialError(f"chave SSH não encontrada: {key_path}")
            kwargs["key_filename"] = str(key_path)
            if self.r.key_passphrase_env:
                kwargs["passphrase"] = os.getenv(self.r.key_passphrase_env)
        password = None
        if self.r.password_env:
            password = os.getenv(self.r.password_env)
            if password is None and not self.r.key_file:
                raise CredentialError(
                    f"variável de ambiente '{self.r.password_env}' não definida"
                )
        elif not self.r.key_file:
            password = os.getenv("MIKROTIK_DEFAULT_PASSWORD")
            if password is None:
                raise CredentialError(
                    "defina key_file, password_env ou MIKROTIK_DEFAULT_PASSWORD"
                )
        if password is not None:
            kwargs["password"] = password
        return kwargs

    def connect(self) -> None:
        client = paramiko.SSHClient()
        known_hosts = resolve_path(self.s["known_hosts_file"])
        if known_hosts.exists():
            client.load_host_keys(str(known_hosts))
        policy = str(self.s.get("host_key_policy", "auto-add")).lower()
        if policy == "reject":
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        elif policy == "warning":
            client.set_missing_host_key_policy(paramiko.WarningPolicy())
        else:
            client.set_missing_host_key_policy(TofuHostKeyPolicy(known_hosts))

        timeout = float(self.s["ssh_timeout"])
        kwargs = dict(
            hostname=self.r.host,
            port=self.r.port,
            username=self.r.username,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            look_for_keys=False,
            allow_agent=False,
        )
        kwargs.update(self._credentials())

        # RouterOS v6 antigos só aceitam assinatura ssh-rsa (SHA-1) em chaves RSA.
        legacy = self.r.ssh_legacy_rsa
        if legacy is None:
            legacy = not self.r.is_v7
        if legacy and "key_filename" in kwargs:
            kwargs["disabled_algorithms"] = {"pubkeys": ["rsa-sha2-512", "rsa-sha2-256"]}

        log.debug("%s: conectando em %s:%s", self.r.name, self.r.host, self.r.port)
        client.connect(**kwargs)
        self.client = client

    def close(self) -> None:
        for obj in (self.sftp, self.client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:  # noqa: BLE001
                pass

    # ---- comandos --------------------------------------------------------- #
    def run(self, command: str) -> str:
        assert self.client is not None
        log.debug("%s: executando %s", self.r.name, command.split(" password=")[0])
        _, stdout, stderr = self.client.exec_command(
            command, timeout=float(self.s["command_timeout"])
        )
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        stdout.channel.recv_exit_status()
        text = (out + err).strip()
        if ROS_ERROR_RE.search(text):
            safe_cmd = command.split(" password=")[0]
            raise RouterCommandError(f"'{safe_cmd}' -> {text[:300]}")
        return text

    def _open_sftp(self) -> paramiko.SFTPClient:
        if self.sftp is None:
            assert self.client is not None
            self.sftp = self.client.open_sftp()
            self.sftp.get_channel().settimeout(float(self.s["command_timeout"]))
        return self.sftp

    @staticmethod
    def _candidates(base: str, ext: str) -> List[str]:
        # Alguns modelos antigos gravam arquivos dentro de "flash/".
        return [f"{base}{ext}", f"flash/{base}{ext}"]

    def _remove_remote(self, base: str, ext: str) -> None:
        sftp = self._open_sftp()
        for path in self._candidates(base, ext):
            try:
                sftp.remove(path)
                log.debug("%s: removido %s", self.r.name, path)
            except IOError:
                continue

    def _wait_for_file(self, base: str, ext: str) -> str:
        """Aguarda o arquivo existir com tamanho estável; retorna o caminho remoto."""
        sftp = self._open_sftp()
        deadline = time.monotonic() + float(self.s["file_wait_timeout"])
        last_size: Dict[str, int] = {}
        while time.monotonic() < deadline:
            for path in self._candidates(base, ext):
                try:
                    size = sftp.stat(path).st_size or 0
                except IOError:
                    continue
                if size > 0 and last_size.get(path) == size:
                    return path
                last_size[path] = size
            time.sleep(1)
        raise RemoteFileError(f"arquivo {base}{ext} não apareceu em {self.s['file_wait_timeout']}s")

    def _download(self, remote: str, local: Path) -> None:
        tmp = local.with_suffix(local.suffix + ".tmp")
        self._open_sftp().get(remote, str(tmp))
        tmp.replace(local)

    # ---- comandos RouterOS ------------------------------------------------ #
    def _backup_command(self, name: str) -> str:
        cmd = f"/system backup save name={name}"
        bkp_pass = os.getenv(self.r.backup_password_env) if self.r.backup_password_env else None
        if bkp_pass:
            cmd += f" password={ros_quote(bkp_pass)}"
        else:
            dont_encrypt = self.r.backup_dont_encrypt
            if dont_encrypt is None:
                dont_encrypt = bool(self.s["backup_dont_encrypt"])
            if dont_encrypt:
                cmd += " dont-encrypt=yes"
        return cmd

    def _export_command(self, name: str) -> str:
        show = self.r.export_show_sensitive
        if show is None:
            show = bool(self.s["export_show_sensitive"])
        cmd = f"/export file={name}"
        if self.r.is_v7 and show:
            cmd += " show-sensitive"      # v7 oculta segredos por padrão
        elif not self.r.is_v7 and not show:
            cmd += " hide-sensitive"      # v6 exibe segredos por padrão
        extra = self.r.export_extra_args
        if extra is None:
            extra = self.s.get("export_extra_args") or ""
        if extra:
            cmd += f" {extra.strip()}"
        return cmd

    # ---- fluxo principal -------------------------------------------------- #
    def execute(self) -> BackupResult:
        started = time.monotonic()
        result = BackupResult(router=self.r.name, host=self.r.host, ok=False)
        bkp_name = self.s["remote_backup_name"]
        exp_name = self.s["remote_export_name"]
        try:
            self.connect()
            self.dest.mkdir(parents=True, exist_ok=True)
            # remove restos de execuções anteriores que tenham falhado
            self._remove_remote(bkp_name, ".backup")
            self._remove_remote(exp_name, ".rsc")
            try:
                self.run(self._backup_command(bkp_name))
                self.run(self._export_command(exp_name))

                remote_bkp = self._wait_for_file(bkp_name, ".backup")
                remote_rsc = self._wait_for_file(exp_name, ".rsc")

                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                backup_local = self.dest / f"{self.r.name}_{stamp}.backup"
                self._download(remote_bkp, backup_local)

                raw_rsc = self.dest / f".{self.r.name}.raw.rsc.download"
                self._download(remote_rsc, raw_rsc)
                cleaned = clean_export(raw_rsc.read_text(encoding="utf-8", errors="replace"))
                raw_rsc.unlink(missing_ok=True)
                validate_export(cleaned)

                rsc_local = self.dest / f"{self.r.name}.rsc"
                tmp = rsc_local.with_suffix(".rsc.tmp")
                tmp.write_text(cleaned, encoding="utf-8")
                tmp.replace(rsc_local)

                prune_binary_backups(self.dest, self.r.name, int(self.s["keep_binary_backups"]))
                result.rsc_path = rsc_local
                result.backup_path = backup_local
                result.ok = True
            finally:
                # nunca deixar lixo na flash do roteador
                try:
                    self._remove_remote(bkp_name, ".backup")
                    self._remove_remote(exp_name, ".rsc")
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s: não foi possível limpar arquivos remotos: %s", self.r.name, exc)
        except Exception as exc:  # noqa: BLE001
            result.error_kind, result.error = classify_error(exc)
        finally:
            self.close()
            result.duration = time.monotonic() - started
        return result


def classify_error(exc: BaseException) -> Tuple[str, str]:
    msg = str(exc) or exc.__class__.__name__
    if isinstance(exc, paramiko.BadHostKeyException):
        return "host key divergente (possível MITM)", msg
    if isinstance(exc, paramiko.AuthenticationException):
        return "falha de autenticação", msg
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout", msg
    if isinstance(exc, paramiko.ssh_exception.NoValidConnectionsError):
        return "conexão recusada/inalcançável", msg
    if isinstance(exc, socket.gaierror):
        return "DNS/host inválido", msg
    if isinstance(exc, paramiko.SSHException):
        return "erro SSH", msg
    if isinstance(exc, RouterCommandError):
        return "erro no comando RouterOS", msg
    if isinstance(exc, RemoteFileError):
        return "arquivo não gerado", msg
    if isinstance(exc, CredentialError):
        return "credencial ausente", msg
    if isinstance(exc, OSError):
        return "erro de rede/IO", msg
    return "erro inesperado", f"{exc.__class__.__name__}: {msg}"


# --------------------------------------------------------------------------- #
# Tratamento do export
# --------------------------------------------------------------------------- #
def clean_export(raw: str) -> str:
    """Remove a linha de data/hora gerada pelo RouterOS e normaliza quebras de linha."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    cleaned: List[str] = []
    for idx, line in enumerate(lines):
        # o carimbo fica no cabeçalho; não toca em comentários do restante do arquivo
        if idx < 5 and EXPORT_TIMESTAMP_RE.match(line):
            continue
        cleaned.append(line.rstrip())
    return "\n".join(cleaned).strip("\n") + "\n"


def validate_export(text: str) -> None:
    """Evita versionar um export vazio/truncado que apagaria o histórico útil."""
    if not any(line.startswith("/") for line in text.splitlines()):
        raise RemoteFileError("export vazio ou inválido (nenhuma seção '/...' encontrada)")


def prune_binary_backups(folder: Path, name: str, keep: int) -> None:
    if keep <= 0:
        return
    files = sorted(folder.glob(f"{name}_*.backup"), key=lambda p: p.name, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink()
            log.debug("removido backup antigo %s", old.name)
        except OSError as exc:
            log.warning("não foi possível remover %s: %s", old, exc)


# --------------------------------------------------------------------------- #
# Git
# --------------------------------------------------------------------------- #
class GitRepo:
    GITIGNORE = "# Gerado por backup_mikrotik.py\n*.backup\n*.tmp\n*.download\n"
    GITATTRIBUTES = "*.rsc diff=routeros\n"

    def __init__(self, path: Path, author_name: str, author_email: str):
        self.path = path
        self.author_name = author_name
        self.author_email = author_email

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["git", "-c", "core.quotepath=off", *args]
        proc = subprocess.run(
            cmd, cwd=self.path, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        if check and proc.returncode != 0:
            raise GitError(f"git {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc

    def ensure(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            log.info("Inicializando repositório Git em %s", self.path)
            self.git("init")
        self._ensure_file(".gitignore", self.GITIGNORE, ["*.backup"])
        self._ensure_file(".gitattributes", self.GITATTRIBUTES, ["diff=routeros"])
        # Cabeçalho do hunk passa a mostrar a seção RouterOS (/ip firewall filter, ...)
        self.git("config", "diff.routeros.xfuncname", "^/.*$")
        if self.git("config", "--local", "--get", "user.name", check=False).returncode != 0:
            self.git("config", "--local", "user.name", self.author_name)
        if self.git("config", "--local", "--get", "user.email", check=False).returncode != 0:
            self.git("config", "--local", "user.email", self.author_email)

    def _ensure_file(self, name: str, content: str, must_contain: List[str]) -> None:
        target = self.path / name
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        missing = [m for m in must_contain if m not in current]
        if missing:
            with target.open("a", encoding="utf-8") as fh:
                if current and not current.endswith("\n"):
                    fh.write("\n")
                fh.write(content)

    def stage(self) -> None:
        self.git("add", "-A", "--", ".gitignore", ".gitattributes")
        if any(self.path.glob("*/*.rsc")) or self.git("ls-files", "--", "*.rsc").stdout.strip():
            self.git("add", "-A", "--", "*.rsc")

    def has_staged_changes(self) -> bool:
        return self.git("diff", "--cached", "--quiet", check=False).returncode == 1

    def staged_status(self) -> List[Tuple[str, str]]:
        out = self.git("diff", "--cached", "--name-status", "--", "*.rsc").stdout
        items = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                items.append((parts[0][0], parts[-1]))
        return items

    def staged_diff(self) -> str:
        return self.git("diff", "--cached", "--no-color", "-U0", "--", "*.rsc").stdout

    def commit(self, message: str) -> str:
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "--short", "HEAD").stdout.strip()

    def push(self, remote: str, branch: str) -> None:
        args = ["push", "-q", remote]
        if branch:
            args.append(f"HEAD:{branch}")
        self.git(*args)


def parse_diff(diff_text: str, statuses: Dict[str, str]) -> List[FileDiff]:
    """Agrupa as linhas alteradas por arquivo e por seção RouterOS."""
    files: List[FileDiff] = []
    current: Optional[FileDiff] = None
    section = "(cabeçalho)"
    hunk_re = re.compile(r"^@@ [^@]+ @@ ?(.*)$")
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            path = line.split(" b/", 1)[-1]
            current = FileDiff(
                router=path.split("/", 1)[0], path=path, status=statuses.get(path, "M")
            )
            files.append(current)
            section = "(cabeçalho)"
            continue
        if current is None or line.startswith(("+++", "---", "index ", "new file", "deleted file")):
            continue
        match = hunk_re.match(line)
        if match:
            section = match.group(1).strip() or "(cabeçalho)"
            continue
        if line[:1] in ("+", "-"):
            content = line[1:]
            if content.startswith("/"):
                section = content.strip()
            if line[0] == "+":
                current.added += 1
            else:
                current.removed += 1
            current.sections.setdefault(section, []).append(line)
    return files


def version_backups(
    settings: Dict[str, Any], backup_root: Path, results: List[BackupResult]
) -> GitReport:
    gcfg = settings["git"]
    repo = GitRepo(backup_root, gcfg["author_name"], gcfg["author_email"])
    repo.ensure()
    repo.stage()
    if not repo.has_staged_changes():
        log.info("Git: nenhuma alteração de configuração detectada.")
        return GitReport(committed=False)

    statuses = {path: st for st, path in repo.staged_status()}
    raw_diff = repo.staged_diff()
    files = parse_diff(raw_diff, statuses)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"Backup automático {now}", ""]
    if files:
        lines.append(f"Roteadores alterados ({len(files)}):")
        for f in files:
            tag = "novo" if f.status == "A" else ("removido" if f.status == "D" else f"+{f.added}/-{f.removed}")
            lines.append(f"- {f.router} ({tag})")
    else:
        lines.append("Atualização de metadados do repositório.")
    failed = [r.router for r in results if not r.ok]
    if failed:
        lines += ["", f"Falhas neste ciclo: {', '.join(failed)}"]
    commit_hash = repo.commit("\n".join(lines))
    log.info("Git: commit %s criado (%d roteador(es) alterado(s)).", commit_hash, len(files))

    if gcfg.get("push"):
        try:
            repo.push(gcfg.get("remote", "origin"), gcfg.get("branch", ""))
            log.info("Git: push realizado para %s.", gcfg.get("remote", "origin"))
        except GitError as exc:
            log.error("Git: falha no push: %s", exc)
    return GitReport(committed=True, commit_hash=commit_hash, files=files, raw_diff=raw_diff)


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
class TelegramNotifier:
    API = "https://api.telegram.org/bot{token}/{method}"
    LIMIT = 4000  # limite do Telegram é 4096 caracteres

    def __init__(self, token: Optional[str], chat_id: Optional[str], thread_id: Optional[str] = None,
                 enabled: bool = True, timeout: int = 20):
        self.token = token
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.timeout = timeout
        self.enabled = bool(enabled and token and chat_id)

    def _post(self, method: str, data: Dict[str, Any], files: Optional[Dict[str, Any]] = None) -> bool:
        if not self.enabled:
            return False
        data = dict(data, chat_id=self.chat_id)
        if self.thread_id:
            data["message_thread_id"] = self.thread_id
        try:
            resp = requests.post(
                self.API.format(token=self.token, method=method),
                data=data, files=files, timeout=self.timeout,
            )
            if resp.status_code != 200:
                log.error("Telegram %s falhou: HTTP %s %s", method, resp.status_code, resp.text[:300])
                return False
            return True
        except requests.RequestException as exc:
            log.error("Telegram %s falhou: %s", method, exc)
            return False

    def send_message(self, text: str) -> bool:
        if len(text) > self.LIMIT:
            text = text[: self.LIMIT - 40] + "\n… (mensagem truncada)"
            # garante que tags <pre>/<b> abertas sejam fechadas
            for tag in ("pre", "code", "b", "i"):
                if text.count(f"<{tag}>") > text.count(f"</{tag}>"):
                    text += f"</{tag}>"
        return self._post("sendMessage", {
            "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true",
        })

    def send_document(self, filename: str, content: bytes, caption: str = "") -> bool:
        return self._post(
            "sendDocument",
            {"caption": caption[:1000], "parse_mode": "HTML"},
            files={"document": (filename, content, "text/plain")},
        )


def mask_secrets(text: str) -> str:
    return SECRET_RE.sub(lambda m: f"{m.group(1)}=******", text)


def build_failure_message(results: List[BackupResult], hostname: str) -> str:
    failed = [r for r in results if not r.ok]
    ok = len(results) - len(failed)
    parts = [
        f"🚨 <b>Backup MikroTik — {len(failed)} falha(s)</b>",
        f"🖥 {html.escape(hostname)} · ✅ {ok} OK · ❌ {len(failed)} falha(s)",
        "",
    ]
    for r in failed:
        parts.append(
            f"❌ <b>{html.escape(r.router)}</b> ({html.escape(r.host)})\n"
            f"   <i>{html.escape(r.error_kind)}</i>: <code>{html.escape(r.error[:200])}</code>"
        )
    return "\n".join(parts)


def build_diff_message(report: GitReport, critical: List[str], max_lines: int, do_mask: bool) -> str:
    def is_critical(section: str) -> bool:
        return any(section.startswith(c) for c in critical)

    parts = [f"📝 <b>Configuração alterada</b> — commit <code>{html.escape(report.commit_hash)}</code>", ""]
    for f in report.files:
        if f.status == "A":
            parts.append(f"🆕 <b>{html.escape(f.router)}</b>: primeiro backup versionado ({f.added} linhas)")
            continue
        if f.status == "D":
            parts.append(f"🗑 <b>{html.escape(f.router)}</b>: arquivo removido do versionamento")
            continue
        crit = [s for s in f.sections if is_critical(s)]
        flag = " ⚠️" if crit else ""
        parts.append(f"📍 <b>{html.escape(f.router)}</b> (+{f.added} / -{f.removed}){flag}")
        ordered = crit + [s for s in f.sections if s not in crit]
        budget = max_lines
        body: List[str] = []
        for section in ordered:
            if budget <= 0:
                body.append("…")
                break
            marker = "⚠️ " if section in crit else ""
            body.append(f"{marker}{section}")
            for line in f.sections[section][:budget]:
                body.append(f"  {mask_secrets(line) if do_mask else line}")
            budget -= len(f.sections[section])
        parts.append("<pre>" + html.escape("\n".join(body)) + "</pre>")
    return "\n".join(parts)


def notify(notifier: TelegramNotifier, settings: Dict[str, Any], results: List[BackupResult],
           report: Optional[GitReport], git_error: Optional[str]) -> None:
    tcfg = settings["telegram"]
    hostname = socket.gethostname()
    if any(not r.ok for r in results):
        notifier.send_message(build_failure_message(results, hostname))
    if git_error:
        notifier.send_message(f"🚨 <b>Erro no versionamento Git</b>\n<code>{html.escape(git_error[:1500])}</code>")
    if report and report.committed and report.files:
        msg = build_diff_message(
            report, settings["critical_sections"], int(settings["diff_max_lines"]), bool(tcfg["mask_secrets"])
        )
        notifier.send_message(msg)
        if tcfg.get("send_full_diff_file") and len(report.raw_diff) > 0:
            content = mask_secrets(report.raw_diff) if tcfg["mask_secrets"] else report.raw_diff
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            notifier.send_document(
                f"mikrotik-diff-{stamp}.diff", content.encode("utf-8"),
                caption=f"Diff completo — commit <code>{html.escape(report.commit_hash)}</code>",
            )
    elif tcfg.get("notify_on_success") and all(r.ok for r in results):
        notifier.send_message(
            f"✅ <b>Backup MikroTik concluído</b>\n{len(results)} roteador(es) OK, sem alterações de configuração."
        )


# --------------------------------------------------------------------------- #
# Execução
# --------------------------------------------------------------------------- #
def run_backups(routers: List[Router], settings: Dict[str, Any], backup_root: Path) -> List[BackupResult]:
    workers = max(1, min(int(settings["max_workers"]), len(routers)))
    log.info("Iniciando backup de %d roteador(es) com %d worker(s).", len(routers), workers)
    results: List[BackupResult] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mk") as pool:
        futures = {pool.submit(MikroTikBackup(r, settings, backup_root).execute): r for r in routers}
        for future in as_completed(futures):
            router = futures[future]
            try:
                res = future.result()
            except Exception as exc:  # noqa: BLE001  (defensivo: execute já trata tudo)
                kind, msg = classify_error(exc)
                res = BackupResult(router=router.name, host=router.host, ok=False, error_kind=kind, error=msg)
            if res.ok:
                log.info("✔ %s (%s) concluído em %.1fs", res.router, res.host, res.duration)
            else:
                log.error("✘ %s (%s) falhou [%s]: %s", res.router, res.host, res.error_kind, res.error)
            results.append(res)
    return sorted(results, key=lambda r: r.router)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Backup e versionamento de configurações MikroTik RouterOS v6/v7.",
        epilog=f"Autor: {__author__}",
    )
    p.add_argument("-c", "--config", default=str(BASE_DIR / "routers.yaml"),
                   help="caminho do inventário (padrão: routers.yaml)")
    p.add_argument("-e", "--env-file", default=str(BASE_DIR / ".env"), help="arquivo .env (padrão: .env)")
    p.add_argument("-o", "--only", nargs="+", metavar="NOME", help="executa apenas os roteadores informados")
    p.add_argument("--no-git", action="store_true", help="não versiona com Git")
    p.add_argument("--no-notify", action="store_true", help="não envia notificações")
    p.add_argument("--list", action="store_true", help="lista o inventário e sai")
    p.add_argument("--test-telegram", action="store_true", help="envia mensagem de teste ao Telegram e sai")
    p.add_argument("-v", "--verbose", action="store_true", help="log detalhado (DEBUG)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    env_file = Path(args.env_file)
    if env_file.exists():
        load_dotenv(env_file, override=False)

    try:
        settings, routers = load_config(Path(args.config))
    except ConfigError as exc:
        sys.stderr.write(f"Erro de configuração: {exc}\n")
        return 2

    setup_logging(resolve_path(settings["log_file"]), args.verbose)
    notifier = TelegramNotifier(
        os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID"), os.getenv("TELEGRAM_THREAD_ID"),
        enabled=bool(settings["telegram"].get("enabled")) and not args.no_notify,
    )

    if settings["telegram"].get("enabled") and not args.no_notify and not notifier.enabled:
        log.warning("Telegram habilitado, mas TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID não definidos: sem alertas.")

    if args.test_telegram:
        if not notifier.enabled:
            log.error("Telegram desabilitado ou TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausentes.")
            return 2
        ok = notifier.send_message(
            f"✅ <b>Teste de notificação</b>\nBackup MikroTik em <code>{html.escape(socket.gethostname())}</code>"
        )
        return 0 if ok else 1

    if args.list:
        for r in routers:
            auth = "chave" if r.key_file else ("senha:" + (r.password_env or "MIKROTIK_DEFAULT_PASSWORD"))
            state = "" if r.enabled else "  [desabilitado]"
            addr = f"{r.host}:{r.port}"
            print(f"{r.name:<20} {addr:<32} {r.ros_version}  user={r.username}  auth={auth}{state}")
        return 0

    selected = [r for r in routers if r.enabled]
    if args.only:
        names = set(args.only)
        unknown = names - {r.name for r in routers}
        if unknown:
            log.error("Roteador(es) não encontrado(s) no inventário: %s", ", ".join(sorted(unknown)))
            return 2
        selected = [r for r in routers if r.name in names]
    if not selected:
        log.error("Nenhum roteador habilitado para backup.")
        return 2

    backup_root = resolve_path(settings["backup_dir"])
    backup_root.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    results = run_backups(selected, settings, backup_root)

    report: Optional[GitReport] = None
    git_error: Optional[str] = None
    if settings["git"].get("enabled", True) and not args.no_git:
        if any(r.ok for r in results) or (backup_root / ".git").exists():
            try:
                report = version_backups(settings, backup_root, results)
            except (GitError, OSError) as exc:
                git_error = str(exc)
                log.error("Falha no versionamento Git: %s", exc)

    notify(notifier, settings, results, report, git_error)

    ok = sum(1 for r in results if r.ok)
    log.info(
        "Resumo: %d/%d OK, %d falha(s), %s em %.1fs.",
        ok, len(results), len(results) - ok,
        f"commit {report.commit_hash}" if report and report.committed else "sem commit",
        time.monotonic() - started,
    )
    return 0 if ok == len(results) and not git_error else 1


if __name__ == "__main__":
    sys.exit(main())
