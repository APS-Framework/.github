from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass
from typing import Dict, List

GITHUB_API_VERSION = "2022-11-28"
SEMVER_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?$")


@dataclass(frozen=True)
class ProjectInfo:
    package_id: str
    project_path: pathlib.Path
    version_prefix: str
    internal_dependencies: List[str]
    tag_prefix: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-type", required=True, choices=("rc", "stable"))
    parser.add_argument("--packages", default="")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--org", default="APS-Framework")
    return parser.parse_args()


def log(message: str) -> None:
    print(message, flush=True)


def fail(message: str) -> None:
    raise SystemExit(message)


def run_command(command: List[str], cwd: pathlib.Path, env: Dict[str, str] | None = None) -> str:
    log(f"> {' '.join(command)}")
    completed = subprocess.run(
        command,
        cwd=str(cwd),
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    if completed.stdout:
        print(completed.stdout, end="")
    if completed.stderr:
        print(completed.stderr, end="", file=sys.stderr)
    # La salida se vuelca siempre, tambien cuando el comando falla: con check=True el
    # CalledProcessError se lanzaba antes de imprimir nada y el error real de dotnet
    # quedaba invisible en el log de Actions.
    if completed.returncode != 0:
        sys.stdout.flush()
        sys.stderr.flush()
        raise subprocess.CalledProcessError(
            completed.returncode, command, completed.stdout, completed.stderr
        )
    return completed.stdout.strip()


def tag_name(tag_prefix: str, version: str) -> str:
    return f"{tag_prefix}{version}"


def parse_semver(version: str) -> tuple[int, int, int, int | None]:
    match = SEMVER_PATTERN.fullmatch(version)
    if not match:
        raise ValueError(f"Formato de version no soportado: {version}")
    major, minor, patch, rc = match.groups()
    return int(major), int(minor), int(patch), int(rc) if rc is not None else None


def version_sort_key(version: str) -> tuple[int, int, int, int, int]:
    major, minor, patch, rc = parse_semver(version)
    if rc is None:
        return major, minor, patch, 1, 0
    return major, minor, patch, 0, rc


def is_rc(version: str) -> bool:
    return parse_semver(version)[3] is not None


def find_text(root: ET.Element, local_name: str) -> str | None:
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == local_name and element.text:
            return element.text.strip()
    return None


def namespace_prefix(tag: str) -> str:
    if tag.startswith("{"):
        return tag.split("}", 1)[0] + "}"
    return ""


def resolve_project_reference(project_path: pathlib.Path, include: str) -> pathlib.Path:
    r"""Ruta absoluta de un <ProjectReference Include>.

    Los csproj suelen escribir la ruta con barras invertidas (..\Otro\Otro.csproj). En el runner
    Linux no son separadores: sin normalizarlas la referencia no casa con ningun proyecto, la
    dependencia interna no se convierte en PackageReference y dotnet pack le asigna la version
    del paquete que se esta empaquetando (/p:Version), que no existe en el feed.
    """
    return (project_path.parent / include.replace("\\", "/")).resolve()


def discover_projects(repo_root: pathlib.Path, selected_from_input: bool) -> Dict[str, ProjectInfo]:
    src_root = repo_root / "src"
    project_paths = sorted(src_root.rglob("*.csproj"))
    if not project_paths:
        fail("ERROR: No se encontro ningun .csproj bajo src")

    raw_data: List[tuple[str, pathlib.Path, str, List[pathlib.Path]]] = []
    package_ids: Dict[str, List[pathlib.Path]] = {}

    for project_path in project_paths:
        try:
            tree = ET.parse(project_path)
        except ET.ParseError as exc:
            fail(f"ERROR: XML malformado en {project_path.as_posix()}: {exc}")
        root = tree.getroot()
        package_id = find_text(root, "PackageId") or project_path.stem
        version_prefix = find_text(root, "VersionPrefix")
        is_packable = (find_text(root, "IsPackable") or "").strip().lower()

        # <IsPackable> es la declaracion explicita de intencion del repositorio y manda
        # sobre cualquier otro indicio. Una contradiccion entre los dos marcadores se
        # corrige en el repo; no se resuelve aqui por nuestra cuenta.
        if is_packable == "false":
            if version_prefix:
                fail(
                    f"ERROR: {project_path.as_posix()} declara <IsPackable>false</IsPackable> "
                    f"pero conserva <VersionPrefix>{version_prefix}</VersionPrefix>.\n"
                    "Retira el <VersionPrefix> (y el <PackageId> si lo tiene) o marcalo como publicable."
                )
            log(f"Ignorando {project_path.name}: <IsPackable>false</IsPackable>.")
            continue

        if not version_prefix:
            if is_packable == "true":
                fail(
                    f"ERROR: {project_path.as_posix()} declara <IsPackable>true</IsPackable> "
                    "pero no tiene <VersionPrefix>.\n"
                    "Anade el <VersionPrefix> o marcalo como no publicable."
                )
            log(f"Ignorando {project_path.name}: no tiene <VersionPrefix>, no es un paquete NuGet publicable.")
            continue

        dependency_paths: List[pathlib.Path] = []
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] != "ProjectReference":
                continue
            include = element.attrib.get("Include", "").strip()
            if not include:
                continue
            dependency_paths.append(resolve_project_reference(project_path, include))

        raw_data.append((package_id, project_path.resolve(), version_prefix, dependency_paths))
        package_ids.setdefault(package_id, []).append(project_path.resolve())

    duplicated_ids = {package_id: paths for package_id, paths in package_ids.items() if len(paths) > 1}
    if duplicated_ids:
        lines = ["ERROR: Hay multiples proyectos con el mismo PackageId. Corrigelos antes de publicar:"]
        for package_id, paths in sorted(duplicated_ids.items()):
            lines.append(f" - {package_id}: {', '.join(path.as_posix() for path in paths)}")
        fail("\n".join(lines))

    if not raw_data:
        fail(
            "ERROR: Este repositorio no declara ningun proyecto publicable bajo src.\n"
            "Un proyecto es un paquete NuGet cuando tiene <IsPackable>true</IsPackable> y <VersionPrefix>.\n"
            "Si el repositorio no publica paquetes, no lances el job de publish."
        )

    path_to_package = {project_path: package_id for package_id, project_path, _, _ in raw_data}
    implicit_single_package = len(raw_data) == 1 and not selected_from_input

    projects: Dict[str, ProjectInfo] = {}
    for package_id, project_path, version_prefix, dependency_paths in raw_data:
        internal_dependencies = [path_to_package[path] for path in dependency_paths if path in path_to_package]
        projects[package_id] = ProjectInfo(
            package_id=package_id,
            project_path=project_path,
            version_prefix=version_prefix,
            internal_dependencies=internal_dependencies,
            tag_prefix="v" if implicit_single_package else f"{package_id}-v",
        )

    return projects


def select_packages(projects: Dict[str, ProjectInfo], packages_raw: str) -> List[str]:
    if packages_raw.strip():
        requested = [item.strip() for item in packages_raw.split(",") if item.strip()]
        if not requested:
            fail("ERROR: El input 'packages' no contiene ningun PackageId valido.")
    elif len(projects) == 1:
        requested = [next(iter(projects))]
    else:
        lines = ["ERROR: Se encontraron multiples .csproj bajo src. Indica 'packages' para evitar ambiguedad."]
        for package_id in sorted(projects):
            lines.append(f" - {package_id}: {projects[package_id].project_path.as_posix()}")
        fail("\n".join(lines))

    selected: List[str] = []
    seen = set()
    for package_id in requested:
        if package_id not in projects:
            lines = [f"ERROR: No se encontro el paquete '{package_id}'.", "Paquetes disponibles:"]
            for available in sorted(projects):
                lines.append(f" - {available}")
            fail("\n".join(lines))
        if package_id not in seen:
            selected.append(package_id)
            seen.add(package_id)
    return selected


def topological_sort(selected: List[str], projects: Dict[str, ProjectInfo]) -> List[str]:
    selected_set = set(selected)
    indegree = {package_id: 0 for package_id in selected}
    graph = {package_id: [] for package_id in selected}

    for package_id in selected:
        for dependency in projects[package_id].internal_dependencies:
            if dependency not in selected_set:
                continue
            graph[dependency].append(package_id)
            indegree[package_id] += 1

    queue = deque(sorted([package_id for package_id, degree in indegree.items() if degree == 0]))
    ordered: List[str] = []

    while queue:
        package_id = queue.popleft()
        ordered.append(package_id)
        for dependant in sorted(graph[package_id]):
            indegree[dependant] -= 1
            if indegree[dependant] == 0:
                queue.append(dependant)

    if len(ordered) != len(selected):
        fail("ERROR: Se detecto un ciclo entre ProjectReference internos. No se puede publicar automaticamente.")

    return ordered


def git_tags(repo_root: pathlib.Path, pattern: str) -> List[str]:
    output = run_command(["git", "tag", "-l", pattern], cwd=repo_root)
    return [line.strip() for line in output.splitlines() if line.strip()]


def calculate_version(project: ProjectInfo, release_type: str, repo_root: pathlib.Path) -> tuple[str, str]:
    version_prefix = project.version_prefix
    if release_type == "stable":
        tag = tag_name(project.tag_prefix, version_prefix)
        if tag in git_tags(repo_root, tag):
            fail(f"ERROR: El tag {tag} ya existe. Actualiza <VersionPrefix> en {project.project_path.as_posix()}.")
        return version_prefix, tag

    existing_tags = git_tags(repo_root, f"{project.tag_prefix}{version_prefix}-rc.*")
    latest_rc = 0
    for existing in existing_tags:
        match = re.search(r"-rc\.(\d+)$", existing)
        if match:
            latest_rc = max(latest_rc, int(match.group(1)))
    version = f"{version_prefix}-rc.{latest_rc + 1}"
    return version, tag_name(project.tag_prefix, version)


def github_api_request(url: str, token: str) -> list[dict]:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "APS-nuget-workflow",
        },
    )
    try:
        with urllib.request.urlopen(request) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return []
        raise


def published_versions(package_id: str, org: str, token: str) -> List[str]:
    """Versiones de package_id publicadas en GitHub Packages (vacía si el paquete aún no existe)."""
    encoded = urllib.parse.quote(package_id, safe="")
    versions: List[str] = []

    for page in range(1, 6):
        url = f"https://api.github.com/orgs/{org}/packages/nuget/{encoded}/versions?per_page=100&page={page}"
        batch = github_api_request(url, token)
        if not batch:
            break
        versions.extend(item.get("name", "").strip() for item in batch if item.get("name"))
        if len(batch) < 100:
            break

    return versions


def ensure_not_published(package_id: str, version: str, tag: str, org: str, token: str) -> None:
    """
    Falla si la versión calculada ya está en GitHub Packages. La versión sale de los tags del repo: si los tags no
    reflejan lo publicado (p. ej. un repo de un solo paquete con tags vX.Y.Z publicado con 'packages', que busca tags
    con prefijo de paquete), se recalcula una versión que ya existe. Antes el push con --skip-duplicate la descartaba
    sin error y se creaban igualmente el tag y la release, apuntando a un código que no es el del paquete publicado.
    """
    if version in published_versions(package_id, org, token):
        fail(
            f"ERROR: {package_id} {version} ya está publicado en GitHub Packages, pero no existe el tag {tag}. "
            "Los tags del repo no reflejan lo publicado: comprueba el formato de tags (con o sin prefijo de paquete) "
            "y el input 'packages' (en un repo de un solo paquete con tags vX.Y.Z, déjalo vacío)."
        )


def latest_published_version(package_id: str, release_type: str, org: str, token: str) -> str:
    versions = published_versions(package_id, org, token)

    parsed_versions = []
    for version in versions:
        try:
            parse_semver(version)
        except ValueError:
            continue
        parsed_versions.append(version)

    if not parsed_versions:
        fail(f"ERROR: No se encontraron versiones publicadas para {package_id} en GitHub Packages.")

    stable_versions = sorted([version for version in parsed_versions if not is_rc(version)], key=version_sort_key)
    rc_versions = sorted([version for version in parsed_versions if is_rc(version)], key=version_sort_key)

    if release_type == "stable":
        if not stable_versions:
            fail(f"ERROR: No existe ninguna version stable publicada para {package_id}.")
        return stable_versions[-1]

    # Canal rc: se prefiere la ultima RC publicada, que es la que lleva el trabajo en curso
    # del que suele depender el paquete que se esta empaquetando. La estable solo gana
    # cuando es posterior a la ultima RC, es decir cuando ese ciclo ya se cerro.
    candidates = []
    if rc_versions:
        candidates.append(rc_versions[-1])
    if stable_versions:
        candidates.append(stable_versions[-1])

    if not candidates:
        fail(f"ERROR: No existe ninguna version publicada compatible para {package_id}.")

    selected = max(candidates, key=version_sort_key)
    if is_rc(selected):
        log(f"Aviso: {package_id} se resolvera contra la ultima RC publicada {selected}.")
    return selected


def resolve_dependency_versions(
    project: ProjectInfo,
    selected_versions: Dict[str, str],
    release_type: str,
    org: str,
    token: str,
    cache: Dict[str, str],
) -> Dict[str, str]:
    resolved: Dict[str, str] = {}
    for dependency in project.internal_dependencies:
        if dependency in selected_versions:
            resolved[dependency] = selected_versions[dependency]
            continue
        if dependency not in cache:
            cache[dependency] = latest_published_version(dependency, release_type, org, token)
        resolved[dependency] = cache[dependency]
    return resolved


def transform_project_file(
    project: ProjectInfo,
    dependency_versions: Dict[str, str],
    projects: Dict[str, ProjectInfo],
) -> pathlib.Path:
    temp_path = project.project_path.with_suffix(".publish.csproj")
    tree = ET.parse(project.project_path)
    root = tree.getroot()
    namespace = namespace_prefix(root.tag)
    assembly_name = find_text(root, "AssemblyName") or project.project_path.stem

    property_groups = [element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "PropertyGroup"]

    if property_groups:
        target_group = property_groups[0]
    else:
        target_group = ET.SubElement(root, f"{namespace}PropertyGroup")

    def set_property(local_name: str, value: str) -> None:
        property_element = None
        for property_group in property_groups:
            for child in property_group:
                if child.tag.rsplit("}", 1)[-1] == local_name:
                    property_element = child
                    break
            if property_element is not None:
                break

        if property_element is None:
            property_element = ET.SubElement(target_group, f"{namespace}{local_name}")

        property_element.text = value

    set_property("PackageId", project.package_id)
    set_property("AssemblyName", assembly_name)

    path_to_package = {info.project_path.resolve(): package_id for package_id, info in projects.items()}

    for item_group in [element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "ItemGroup"]:
        children = list(item_group)
        replacements: List[tuple[int, ET.Element]] = []
        removals: List[ET.Element] = []
        for index, child in enumerate(children):
            if child.tag.rsplit("}", 1)[-1] != "ProjectReference":
                continue
            include = child.attrib.get("Include", "").strip()
            if not include:
                continue
            referenced_path = resolve_project_reference(project.project_path, include)
            dependency = path_to_package.get(referenced_path)
            if dependency is None:
                continue
            version = dependency_versions.get(dependency)
            if version is None:
                continue
            package_reference = ET.Element(f"{namespace}PackageReference", {"Include": dependency, "Version": version})
            for metadata in child:
                metadata_name = metadata.tag.rsplit("}", 1)[-1]
                if metadata_name in {"IncludeAssets", "ExcludeAssets", "PrivateAssets"}:
                    package_reference.append(copy.deepcopy(metadata))
            replacements.append((index, package_reference))
            removals.append(child)

        for child in removals:
            item_group.remove(child)
        offset = 0
        for index, replacement in replacements:
            item_group.insert(index + offset, replacement)
            offset += 1

    if namespace.startswith("{"):
        ET.register_namespace("", namespace[1:-1])
    tree.write(temp_path, encoding="utf-8", xml_declaration=True)
    return temp_path


def find_created_package(output_dir: pathlib.Path) -> pathlib.Path:
    packages = sorted(path for path in output_dir.glob("*.nupkg") if not path.name.endswith(".symbols.nupkg"))
    if not packages:
        fail(f"ERROR: No se genero ningun paquete en {output_dir.as_posix()}")
    return packages[-1]


def cleanup_temp_file(path: pathlib.Path) -> None:
    if path.exists():
        path.unlink()


def create_tag(repo_root: pathlib.Path, tag: str) -> None:
    run_command(["git", "config", "user.name", "github-actions[bot]"], cwd=repo_root)
    run_command(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"], cwd=repo_root)
    run_command(["git", "tag", tag], cwd=repo_root)
    run_command(["git", "push", "origin", tag], cwd=repo_root)


def delete_tag(repo_root: pathlib.Path, tag: str) -> None:
    try:
        run_command(["git", "push", "origin", f":refs/tags/{tag}"], cwd=repo_root)
    finally:
        subprocess.run(["git", "tag", "-d", tag], cwd=str(repo_root), check=False, text=True, capture_output=True)


def create_release(repo_root: pathlib.Path, tag: str, release_type: str, env: Dict[str, str]) -> None:
    command = ["gh", "release", "create", tag, "--title", tag, "--generate-notes"]
    if release_type == "rc":
        command.append("--prerelease")
    run_command(command, cwd=repo_root, env=env)


def publish_package(
    project: ProjectInfo,
    version: str,
    tag: str,
    dependency_versions: Dict[str, str],
    projects: Dict[str, ProjectInfo],
    repo_root: pathlib.Path,
    release_type: str,
    local_feed_dir: pathlib.Path,
    runtime_env: Dict[str, str],
    feed_url: str,
    publish_token: str,
) -> None:
    log(f"\n=== Publicando {project.package_id} {version} ===")
    if dependency_versions:
        for dependency, dependency_version in sorted(dependency_versions.items()):
            log(f"Dependencia interna resuelta: {dependency} -> {dependency_version}")

    temp_project = transform_project_file(project, dependency_versions, projects)
    output_dir = repo_root / ".artifacts" / "nupkgs" / project.package_id
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        run_command(
            [
                "dotnet",
                "restore",
                temp_project.as_posix(),
                "--source",
                local_feed_dir.as_posix(),
                "--source",
                "https://api.nuget.org/v3/index.json",
                "--source",
                feed_url,
            ],
            cwd=repo_root,
            env=runtime_env,
        )
        run_command(
            [
                "dotnet",
                "pack",
                temp_project.as_posix(),
                "-c",
                "Release",
                "--no-restore",
                f"/p:Version={version}",
                "--output",
                output_dir.as_posix(),
            ],
            cwd=repo_root,
            env=runtime_env,
        )
        package_file = find_created_package(output_dir)
        shutil.copy2(package_file, local_feed_dir / package_file.name)
        run_command(
            [
                "dotnet",
                "nuget",
                "push",
                package_file.as_posix(),
                "--source",
                feed_url,
                "--api-key",
                publish_token,
                # Sin --skip-duplicate: un duplicado debe fallar antes de crear tag y release (ver ensure_not_published).
            ],
            cwd=repo_root,
            env=runtime_env,
        )
        create_tag(repo_root, tag)
        try:
            create_release(repo_root, tag, release_type, runtime_env)
        except subprocess.CalledProcessError:
            log(f"Fallo al crear la release {tag}. Eliminando el tag para evitar inconsistencias.")
            delete_tag(repo_root, tag)
            raise
    finally:
        cleanup_temp_file(temp_project)


def main() -> None:
    args = parse_args()
    repo_root = pathlib.Path(args.repo_root).resolve()
    feed_url = f"https://nuget.pkg.github.com/{args.org}/index.json"
    token = os.environ.get("APS_NUGET_TOKEN", "").strip()
    if not token:
        fail("ERROR: Falta la variable de entorno APS_NUGET_TOKEN.")
    publish_token = os.environ.get("NUGET_PUBLISH_TOKEN", "").strip()
    if not publish_token:
        fail("ERROR: Falta la variable de entorno NUGET_PUBLISH_TOKEN.")
    gh_token = os.environ.get("GH_TOKEN", "").strip()
    if not gh_token:
        fail("ERROR: Falta la variable de entorno GH_TOKEN.")

    selected_from_input = bool(args.packages.strip())
    projects = discover_projects(repo_root, selected_from_input)
    selected = select_packages(projects, args.packages)
    ordered = topological_sort(selected, projects)
    log("Orden de publicacion: " + " -> ".join(ordered))

    selected_versions: Dict[str, str] = {}
    selected_tags: Dict[str, str] = {}
    for package_id in ordered:
        version, tag = calculate_version(projects[package_id], args.release_type, repo_root)
        selected_versions[package_id] = version
        selected_tags[package_id] = tag
        log(f"Version calculada para {package_id}: {version} ({tag})")

    # Antes de empaquetar nada: ninguna de las versiones calculadas puede estar ya publicada.
    for package_id in ordered:
        ensure_not_published(package_id, selected_versions[package_id], selected_tags[package_id], args.org, token)

    runtime_env = os.environ.copy()
    local_feed_dir = repo_root / ".artifacts" / "local-feed"
    if local_feed_dir.exists():
        shutil.rmtree(local_feed_dir)
    local_feed_dir.mkdir(parents=True, exist_ok=True)
    published_cache: Dict[str, str] = {}
    for package_id in ordered:
        project = projects[package_id]
        dependency_versions = resolve_dependency_versions(
            project=project,
            selected_versions=selected_versions,
            release_type=args.release_type,
            org=args.org,
            token=token,
            cache=published_cache,
        )
        publish_package(
            project=project,
            version=selected_versions[package_id],
            tag=selected_tags[package_id],
            dependency_versions=dependency_versions,
            projects=projects,
            repo_root=repo_root,
            release_type=args.release_type,
            local_feed_dir=local_feed_dir,
            runtime_env=runtime_env,
            feed_url=feed_url,
            publish_token=publish_token,
        )


if __name__ == "__main__":
    main()
