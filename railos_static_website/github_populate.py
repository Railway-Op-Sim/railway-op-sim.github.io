import datetime
import glob
import hashlib
import http
import json
import os
import pathlib
import re
import shutil
import tempfile
import typing
import urllib.parse
import zipfile
import logging

import pycountry
import requests
import semver
import toml
from pycountry import countries
from railostools.metadata.validation import validate
from requests.models import Response

from railos_static_website.models import FileStorage, Installer, Project, Version
from railos_static_website.utilities import hash_file

GITHUB_RESTAPI_ENDPOINT: str = "https://api.github.com"
RAILOS_GITHUB_ORGANISATION: str = "Railway-Op-Sim"
MEDIA_DIRECTORY: pathlib.Path = (
    pathlib.Path(__file__).parents[1].joinpath("dist", "media", "project_images")
)

logging.basicConfig(level=logging.INFO)
LOGGER = logging.getLogger("RailOSStaticSite")


class GitHubRailOSProjectData:
    """Retrieve RailOS project repositories and populate database."""

    def __init__(
        self, destination: pathlib.Path, user_name: str, api_token: str | None
    ) -> None:
        super().__init__()
        self._error_log: pathlib.Path = pathlib.Path(__file__).parent.joinpath(
            "project_errors.log"
        )
        self._error_log.unlink(missing_ok=True)
        self._repo_list: list[dict[str, str]] = []
        self._release_list: dict[str, list[str]] = {}
        self._params: dict[str, int] = {"per_page": 100}
        self._headers: dict[str, str] = {}
        self._api_token: str | None = api_token

        _cache_file: pathlib.Path = destination.joinpath("restapi_cache.json")
        _data_cache: pathlib.Path = destination.joinpath("gh_data_cache")
        _data_cache.mkdir(exist_ok=True)

        self._retrieve_or_get_metadata(user_name, _cache_file)
        self._installer_repo: str = "NSIS-Windows-Installer"
        self._filter_to_project_repos()
        self._filter_to_released_projects(_data_cache)
        self.projects: dict[str, dict[str, Project]] = self._build_versions()
        self.installers: dict[semver.Version, Installer] = self._get_installers(
            user_name
        )

    def error(self, msg: str) -> None:
        LOGGER.warning(f"{msg}")
        with self._error_log.open("a") as out_f:
            _ = out_f.write(msg)

    def _get_installers(self, user_name: str) -> dict[semver.Version, Installer]:
        _api_url: str = "/".join(
            (
                GITHUB_RESTAPI_ENDPOINT,
                "repos",
                RAILOS_GITHUB_ORGANISATION,
                self._installer_repo,
                "releases",
            )
        )
        self._headers = {"User-Agent": user_name}

        if self._api_token:
            LOGGER.info("Using API Token")
            self._headers = {"Authorization": f"Bearer {self._api_token}"}

        _org_repos: Response = requests.get(
            _api_url,
            params=self._params,
            headers=self._headers,
        )

        if _org_repos.status_code != http.HTTPStatus.OK:
            self.error("Failed to retrieve latest installer versions.")
            return {}

        _latest_release = _org_repos.json()[0]
        _installers: dict[semver.Version, Installer] = {}

        for asset in _latest_release.get("assets", []):
            _name: str = asset["name"]
            _version: str = (
                _name.replace("Install_RailOS_", "")
                .replace("_", ".")
                .replace(".exe", "")
            )
            _parsed_url = urllib.parse.urlparse(asset["browser_download_url"])

            _file_remote_data = {
                "scheme": _parsed_url.scheme,
                "netloc": _parsed_url.netloc,
                "path": _parsed_url.path,
                "sha256_hash": asset["digest"],
            }
            _semversion = semver.Version.parse(_version)
            _installers[_semversion] = Installer(
                semantic_version=_semversion,
                download_url=FileStorage(**_file_remote_data),
            )
        return _installers

    @property
    def latest_projects(self) -> dict[str, Project]:
        _all: dict[tuple[str, str], Version] = {}
        for country_label, country_data in self.projects.items():
            for project_label, project in country_data.items():
                _all[(country_label, project_label)] = sorted(
                    project.versions.items(), key=lambda i: i[1].release_date
                )[0][1]
        _all = dict(sorted(_all.items(), key=lambda i: i[1].release_date))
        _out: dict[str, Project] = {}
        for i, (country, key) in enumerate(_all):
            if i == 5:
                break
            _out[key] = self.projects[country][key]
        return _out

    def _retrieve_or_get_metadata(
        self, user_name: str, cache_file: pathlib.Path
    ) -> None:
        if cache_file.exists():
            LOGGER.info("Using cache for Repository Listings...")
            with cache_file.open() as in_f:
                self._repo_list = json.load(in_f)
            return

        _org_repos_url: str = "/".join(
            (GITHUB_RESTAPI_ENDPOINT, "orgs", RAILOS_GITHUB_ORGANISATION, "repos")
        )

        self._headers = {"User-Agent": user_name}

        if self._api_token:
            LOGGER.info("Using API Token")
            self._headers = {"Authorization": f"Bearer {self._api_token}"}

        next_page: str = f"{_org_repos_url}?page=1"

        while next_page:
            LOGGER.info(f"Getting page {next_page}")

            _org_repos: Response = requests.get(
                next_page,
                params=self._params,
                headers=self._headers,
            )

            if _org_repos.status_code != 200:
                self.error(
                    "Failed to retrieve data from GitHub, "
                    + f"request to '{_org_repos_url}' "
                    + f"returned status code {_org_repos.status_code}"
                )
                return

            cache_file.parent.mkdir(exist_ok=True)

            self._repo_list += _org_repos.json()
            LOGGER.info(f"Appended: {list(i['name'] for i in _org_repos.json())}")

            _new_page = _org_repos.links.get("next", {}).get("url")
            if _new_page == next_page:
                break
            next_page = _new_page

        with cache_file.open("w") as out_file:
            json.dump(self._repo_list, out_file, indent=2)

    def _filter_to_project_repos(self) -> None:
        LOGGER.info("Filtering project repositories.")
        _permitted_country_codes: list[str] = ["FN"] + [i.alpha_2 for i in countries]
        _name_check_regex = r"^(\w{2})-.+$"

        _storables: list[dict[str, str]] = []

        for result in self._repo_list or []:
            # look for valid repository names
            if not (iso2 := re.findall(_name_check_regex, result["name"])):
                self.error(
                    f"Skipping repository '{result['name']}' as name not a valid project repository"
                )
                continue
            if iso2[0] not in _permitted_country_codes:
                self.error(
                    f"Skipping repository '{result['name']}' as country code '{iso2[0]}' not valid"
                )
                continue
            _storables.append(result)

        if _storables:
            self._repo_list = _storables
        else:
            raise RuntimeError("No results retrieved after project filter applied")

    def _filter_to_released_projects(self, data_cache: pathlib.Path) -> None:
        LOGGER.info("Filtering on releases.")
        _release_results = []
        for result in self._repo_list or []:
            _json_file: pathlib.Path = data_cache.joinpath(
                f"{result['name'].replace('-', '_')}_cache.json"
            )
            if _json_file.exists():
                LOGGER.info(f"Using cache file '{_json_file}'...")
                self._release_list[result["name"]] = json.load(open(_json_file))
                _release_results.append(result)
                continue

            LOGGER.info(
                "Retrieving data for %s %s",
                result["name"],
                result["releases_url"].replace("{/id}", ""),
            )
            _releases_req = requests.get(
                result["releases_url"].replace("{/id}", ""),
                headers=self._headers,
                params=self._params,
            )

            if _releases_req.status_code != http.HTTPStatus.OK or not (
                _release_json := _releases_req.json()
            ):
                self.error(f"Skipping {result['name']} as no releases.")
                continue
            self._release_list[result["name"]] = _release_json

            with _json_file.open("w") as out_f:
                json.dump(_release_json, out_f, indent=2)

            LOGGER.info("Found %d releases.", len(self._release_list[result["name"]]))
            _release_results.append(result)

        if _release_results:
            self._repo_list = _release_results
        else:
            raise RuntimeError("No results retrieved after release filter applied")

    def _get_file_metadata(
        self, download_url: str
    ) -> tuple[dict[str, str], dict[str, str], str, str]:
        with tempfile.TemporaryDirectory() as tempd:
            _download_loc: pathlib.Path = pathlib.Path(tempd).joinpath("download.zip")
            _request = requests.get(download_url)
            _ = _download_loc.write_bytes(_request.content)
            _out_zip: str = os.path.join(tempd, "download")
            try:
                with zipfile.ZipFile(_download_loc) as z_out:
                    z_out.extractall(_out_zip)
            except Exception:
                self.error(f"Failed to extract zip file '{_download_loc}'")
                return {}, {}, "", ""
            with _download_loc.open("rb") as in_f:
                _digest = hashlib.file_digest(in_f, "sha256")
            _metadata_files = glob.glob(
                os.path.join(_out_zip, "**", "*.toml"), recursive=True
            )

            if not os.path.isdir(MEDIA_DIRECTORY):
                os.makedirs(MEDIA_DIRECTORY)

            if not _metadata_files:
                self.error(
                    f"WARNING: Failed to obtain metadata for project from '{download_url}'"
                )
                LOGGER.info(f"Package contents: {os.listdir(_out_zip)}")
                return {}, {}, "", ""

            _metadata_file: str = _metadata_files[0]

            try:
                validate(_metadata_file)
            except Exception as e:
                self.error(
                    f"WARNING: Metadata validation failed for project from '{download_url}':\n{e}"
                )
                LOGGER.info(f"Validation returned: {e}")
                return {}, {}, "", ""

            _metadata = toml.load(_metadata_file)

            _image_file: str = _metadata["img_files"][0]
            _image_local: list[str] = glob.glob(
                os.path.join(_out_zip, "*", "Images", _image_file)
            )

            if not _image_local:
                _image_local = glob.glob(os.path.join(_out_zip, "*", "Images", "*"))

            try:
                _ = shutil.copy(
                    _image_local[0], os.path.join(MEDIA_DIRECTORY, _image_file)
                )
                _image_local_data = "/".join(["/media/project_images", _image_file])
            except IndexError:
                self.error(
                    f"Failed to get local image data for '{_metadata["name"]}'. "
                    + f"Expected file '{_image_file}' in Images folder of archive, but this does not exist."
                )
                return {}, {}, "", ""

            _hash = hash_file(f"{_download_loc}")

            _parsed_url = urllib.parse.urlparse(download_url)

            _file_remote_data = {
                "scheme": _parsed_url.scheme,
                "netloc": _parsed_url.netloc,
                "path": _parsed_url.path,
                "sha256_hash": _hash,
            }

        return _metadata, _file_remote_data, _image_local_data, _digest.hexdigest()

    def _build_file_storage(
        self, file_store_data: dict[str, typing.Any]
    ) -> FileStorage:
        return FileStorage(**file_store_data)

    def _build_project(
        self, metadata: dict[str, typing.Any], author: str
    ) -> Project | None:
        _name: str | None = None
        try:
            _name = metadata["name"]
            _display_name: str | None = metadata["display_name"]
            _factual: bool = metadata["factual"]
            _description: str | None = metadata["description"]
            _years: list[int] = (
                [year]
                if (year := metadata.get("year"))
                else [scenario["year"] for scenario in metadata.get("scenario", [])]
            )
            if not _years:
                raise KeyError("year")
            _country_code: str = metadata["country_code"]
        except KeyError as e:
            self.error(
                f"Cannot store project '{_name}', missing metadata. Missing key: {e}"
            )
            return

        if not _name:
            self.error(f"Metadata '{metadata}' has empty name.")
            raise ValueError("Expected name for project.")

        return Project(
            name=_name.replace("_", " "),
            display_name=(_display_name or _name).replace("_", " "),
            factual=_factual,
            description=_description,
            years=_years,
            country_code=_country_code,
            author=author,
            versions={},
        )

    def _build_versions(self) -> dict[str, dict[str, Project]]:
        _projects: dict[str, dict[str, Project]] = {}
        for repository in self._repo_list:
            _releases: list[dict[str, str]] = self._release_list[repository["name"]]

            _project: Project | None = None
            _project_name: str | None = None

            for release in _releases:
                if not (_assets := release["assets"]):
                    self.error(
                        f"Ignoring '{release['tag_name']}' for '{release['name']}' as no assets available."
                    )
                    continue
                _meta_data, _file_data, _image_data, _zip_hash = (
                    self._get_file_metadata(_assets[0]["browser_download_url"])
                )
                if not _meta_data:
                    continue
                _storage = self._build_file_storage(_file_data)
                _project_name_search = re.match(
                    r"\/(\w{2}-.*)\/", _assets[0]["browser_download_url"]
                )
                _contributors: list[str] = _meta_data.get("contributors", [])
                _author: str = _meta_data["author"]
                if not _project:
                    _project = self._build_project(_meta_data, author=_author)
                    if not _project:
                        continue
                _project_name = _project.websafe_name
                if _project_name_search:
                    _project_name = _project_name_search[1]
                LOGGER.info(
                    f"Creating version '{_meta_data['version']}' for '{_project.name}'"
                )
                _project_name = _project_name.replace("_", "")
                if not _project_name:
                    self.error("Project name not defined")
                    continue
                _prog_min_version: str | None = _meta_data.get("minimum_required")
                _version = Version(
                    semantic_version=semver.Version.parse(_meta_data["version"]),
                    release_date=datetime.datetime.strptime(
                        _meta_data["release_date"], "%Y-%m-%d"
                    ).date(),
                    has_session_file=len(_meta_data.get("ssn_files", [])) > 0,
                    minimum_required_railos=(
                        semver.Version.parse(_prog_min_version)
                        if _prog_min_version
                        else None
                    ),
                    download_url=_storage,
                    image_url=_image_data,
                    contributors=_contributors,
                    project_name=_project_name,
                    download_hash=_zip_hash,
                )
                _project.versions[_version.semantic_version] = _version
            if _project and _project_name:
                if _project.country_code == "FN":
                    _country = "Fictional"
                else:
                    _country_res = pycountry.countries.get(
                        alpha_2=_project.country_code
                    )
                    if hasattr(_country_res, "common_name"):
                        _country = _country_res.common_name
                    else:
                        _country = _country_res.name
                _ = _projects.setdefault(_country, {})
                _projects[_country][_project_name] = _project

        return _projects
