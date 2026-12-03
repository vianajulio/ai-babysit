"""Extração de arquivos alterados e peso (linhas adicionadas) via git.

Reutilizado por `_commit_files` (mcp_server_standalone.py) e pelo planejador
de revisão de PR em partes.
"""
import subprocess
from pathlib import Path

from app.gates.changed_file import ChangedFile

# Sentinela aceita no lugar de `head`: compara `base` com a árvore de trabalho
# atual (incluindo arquivos não rastreados) em vez de com um commit.
WORKTREE_REF = "WORKTREE"

__all__ = [
    "ChangedFile",
    "WORKTREE_REF",
    "changed_files_with_weight",
    "file_diffs",
    "new_paths",
    "resolve_commit",
    "run_git",
]


def run_git(
    args: list[str],
    cwd: Path,
    *,
    input_text: str | None = None,
    allow_failure: bool = False,
) -> str:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            # Git emite UTF-8; sem isso o Windows decodifica em cp1252 e corrompe acentos.
            encoding="utf-8",
            errors="replace",
            input=input_text,
            timeout=30,
            # `input` e `stdin` são mutuamente exclusivos em subprocess.run;
            # passar os dois levantava ValueError sempre que havia entrada
            # (o fallback de árvore vazia em `resolve_commit`).
            stdin=None if input_text is not None else subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("git não está instalado") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("comando git excedeu o timeout") from exc

    if completed.returncode != 0 and not allow_failure:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(f"git falhou: {detail[-500:]}")
    return completed.stdout


def resolve_commit(repo_root: Path, ref: str) -> str:
    """Resolve `ref` para o SHA do commit correspondente.

    Quando `ref` é o pai de um commit raiz (ex.: ``"<sha>^"`` de um commit sem
    pai), devolve o SHA da árvore vazia do Git em vez de propagar o erro, para
    que o diff continue funcionando no primeiro commit do repositório.
    """
    try:
        return run_git(["rev-parse", "--verify", f"{ref.strip()}^{{commit}}"], repo_root).strip()
    except RuntimeError:
        if ref.strip().endswith("^"):
            return run_git(["hash-object", "-t", "tree", "--stdin"], repo_root, input_text="").strip()
        raise


def _safe_relative_path(path_str: str) -> str:
    path = Path(path_str)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"caminho git inválido: {path_str}")
    return path.as_posix()


# Um arquivo não rastreado é lido do disco (o git não tem blob dele). Teto e
# detecção de binário evitam despejar um dump ou um zip no contexto do revisor.
_MAX_UNTRACKED_BYTES = 512_000


def _contained_path(repo_root: Path, relative: str) -> Path | None:
    """Caminho absoluto dentro do repositório, ou `None` se escapar dele.

    `_safe_relative_path` só olha o texto; um symlink não rastreado apontando
    para fora (`notas -> ~/.ssh/id_rsa`) passaria por ele e teria o conteúdo
    lido para dentro do diff entregue ao subagente.
    """
    root = repo_root.resolve()
    candidate = (root / relative).resolve()
    if candidate == root or root not in candidate.parents:
        return None
    return candidate


def _read_untracked(repo_root: Path, relative: str) -> str | None:
    """Conteúdo textual de um arquivo não rastreado, ou `None` se não servir."""
    target = _contained_path(repo_root, relative)
    if target is None or target.is_symlink() or not target.is_file():
        return None
    try:
        if target.stat().st_size > _MAX_UNTRACKED_BYTES:
            return None
        raw = target.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="replace")


def _untracked_files(repo_root: Path) -> list[ChangedFile]:
    """Arquivos novos ainda não rastreados, com o próprio tamanho como peso.

    `git diff` não os enxerga; numa revisão de árvore de trabalho eles costumam
    ser justamente o código novo que mais interessa revisar. Binário e arquivo
    grande demais pesam 0, como o git já faz no `--numstat`.
    """
    output = run_git(["ls-files", "--others", "--exclude-standard", "-z"], repo_root)
    files: list[ChangedFile] = []
    for path_str in output.split("\0"):
        if not path_str:
            continue
        relative = _safe_relative_path(path_str)
        content = _read_untracked(repo_root, relative)
        added_lines = len(content.splitlines()) if content is not None else 0
        files.append(ChangedFile(path=relative, added_lines=added_lines, status="A"))
    return files


def _name_status(repo_root: Path, base: str, head: str) -> dict[str, str]:
    """Status do git por arquivo (`A`, `M`, `R`…) entre `base` e `head`.

    Vem de uma chamada separada porque `--numstat` traz o peso mas não o
    status, e o gate precisa dos dois: peso para balancear as fatias, status
    para saber se um arquivo nasceu nesta mudança.
    """
    args = ["diff", "--name-status", "-z", "--no-renames", "--diff-filter=ACMRT", base]
    if head != WORKTREE_REF:
        args.append(head)
    output = run_git(args, repo_root, allow_failure=True)

    fields = [field for field in output.split("\0") if field]
    statuses: dict[str, str] = {}
    for status, path_str in zip(fields[::2], fields[1::2]):
        try:
            statuses[_safe_relative_path(path_str)] = status[:1].upper()
        except ValueError:
            continue
    return statuses


def new_paths(files) -> set[str]:
    """Caminhos criados por esta mudança, prontos para o `file_size`."""
    return {file.path for file in files if file.status.upper().startswith("A")}


def _synthetic_diff(repo_root: Path, path: str) -> str:
    """Diff de um arquivo não rastreado, que `git diff` não enxerga.

    Formato compatível com o que um revisor espera ler (cabeçalho + linhas
    prefixadas por ``+``), sem depender de `--no-index`, que se comporta de
    forma diferente entre plataformas.
    """
    content = _read_untracked(repo_root, path)
    if content is None:
        # Binário, grande demais ou fora da raiz: anuncia em vez de omitir, para
        # o revisor saber que o arquivo existe e não foi mostrado.
        return f"--- /dev/null\n+++ b/{path}\nBinary file or too large to show\n"

    lines = content.splitlines()
    body = "\n".join(f"+{line}" for line in lines)
    return f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n{body}\n"


def _split_combined_diff(combined: str, expected_paths: set[str]) -> dict[str, str]:
    """Fatia a saída de um único `git diff` por arquivo (`diff --git a/<p> b/<p>`)."""
    parsed: dict[str, str] = {}
    if not combined:
        return parsed
    chunks = combined.split("\ndiff --git ")
    for index, chunk in enumerate(chunks):
        block = chunk if index == 0 else "diff --git " + chunk
        if not block.startswith("diff --git "):
            continue
        first_line = block.split("\n", 1)[0]
        for candidate in expected_paths:
            if first_line == f"diff --git a/{candidate} b/{candidate}":
                parsed[candidate] = block if block.endswith("\n") else block + "\n"
                break
    return parsed


def _untracked_subset(repo_root: Path, paths: list[str]) -> set[str]:
    if not paths:
        return set()
    output = run_git(
        ["ls-files", "--others", "--exclude-standard", "-z", "--", *paths],
        repo_root,
        allow_failure=True,
    )
    return {_safe_relative_path(p) for p in output.split("\0") if p}


def file_diffs(
    repo_root: Path,
    base: str,
    head: str,
    paths: list[str],
    *,
    context_lines: int = 3,
) -> dict[str, str]:
    """Diff unificado por arquivo, na ordem de `paths`, usando um único `git diff`."""
    safe_paths = [_safe_relative_path(path) for path in paths]
    if not safe_paths:
        return {}

    worktree_mode = head == WORKTREE_REF
    batch_args = ["diff", f"--unified={context_lines}", "--no-renames", base]
    if not worktree_mode:
        batch_args.append(head)
    batch_args.extend(["--", *safe_paths])
    combined = run_git(batch_args, repo_root, allow_failure=True)
    parsed = _split_combined_diff(combined, set(safe_paths))

    untracked = (
        _untracked_subset(repo_root, [p for p in safe_paths if not parsed.get(p, "").strip()])
        if worktree_mode
        else set()
    )

    diffs: dict[str, str] = {}
    for path in safe_paths:
        output = parsed.get(path)
        if output is None:
            single_args = ["diff", f"--unified={context_lines}", "--no-renames", base]
            if not worktree_mode:
                single_args.append(head)
            single_args.extend(["--", path])
            output = run_git(single_args, repo_root, allow_failure=True)
        if not output.strip() and worktree_mode and path in untracked:
            output = _synthetic_diff(repo_root, path)
        diffs[path] = output
    return diffs


def changed_files_with_weight(repo_root: Path, base: str, head: str) -> list[ChangedFile]:
    """Lista os arquivos alterados entre `base` e `head` com o peso (linhas
    adicionadas) de cada um, usado para balancear os shards da revisão em
    partes. Arquivos binários (marcados com ``-`` pelo git) recebem
    `added_lines=0`.

    Com `head == WORKTREE_REF`, compara `base` com a árvore de trabalho atual e
    inclui os arquivos não rastreados.
    """
    statuses = _name_status(repo_root, base, head)
    worktree_mode = head == WORKTREE_REF
    diff_args = ["diff", "--numstat", "-z", "--no-renames", "--diff-filter=ACMRT", base]
    if not worktree_mode:
        diff_args.append(head)
    output = run_git(diff_args, repo_root)

    changed_files: list[ChangedFile] = []
    for record in output.split("\0"):
        if not record:
            continue
        added_str, _removed_str, path_str = record.split("\t", 2)
        added_lines = 0 if added_str == "-" else int(added_str)
        relative = _safe_relative_path(path_str)
        changed_files.append(ChangedFile(
            path=relative,
            added_lines=added_lines,
            status=statuses.get(relative, "M"),
        ))

    if worktree_mode:
        known = {file.path for file in changed_files}
        changed_files.extend(
            file for file in _untracked_files(repo_root) if file.path not in known
        )
    return changed_files
