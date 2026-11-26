"""One bounded, fail-closed Oracle Compute provisioning pass."""

import base64
import email.utils
import hashlib
import ipaddress
import json
import os
import random
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

import oci

REGION = "eu-frankfurt-1"
NAME = "Diana"
SHAPE = "VM.Standard.A1.Flex"
VNC_NAME = "opencode-vcn"
SUBNET_NAME = "public subnet-opencode-vcn"
OCPUS, MEMORY, DISK = 1, 6, 50
MAX_OCPUS, MAX_MEMORY, MAX_DISK = 2, 12, 200
IMAGE = re.compile(r"Canonical-Ubuntu-24\.04-Minimal-aarch64-\d{4}\.\d{2}\.\d{2}-\d+")
TAG = "diana-vm-catcher"
RETRY = oci.retry.NoneRetryStrategy()
WORKFLOW = "oracle-vm.yml"
STATE_PREFIX = "Служебное состояние Oracle Always Free VPS. Не редактируйте вручную.\n"
WINDOW = 12 * 3600  # Stay well inside the 24-hour OCI idempotency-token lifetime.
DEAD = {"TERMINATED", "DELETED"}
TEMPORARY = {408, 429, 500, 502, 503, 504}
PUBLIC_CODES = {
    "CannotParseRequest", "InvalidParameter", "LimitExceeded", "QuotaExceeded",
    "NotAuthenticated", "NotAuthorizedOrNotFound", "NotFound", "Forbidden",
    "InternalError", "TooManyRequests", "Conflict", "InvalidatedRetryToken",
}


class Stop(Exception):
    """Messages must be safe for a public Actions log."""


class Pause(Exception):
    def __init__(self, seconds=0):
        self.seconds = seconds


class DeniedCapacity(Exception):
    pass


class RejectedThrottle(Pause):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def log(message):
    print(message, flush=True)


def env(name, pattern):
    value = os.environ.get(name, "").strip()
    if not re.fullmatch(pattern, value):
        raise Stop(f"Отсутствует или неверно заполнен параметр {name}.")
    return value


def retry_after(headers):
    value = (headers or {}).get("retry-after") or (headers or {}).get("Retry-After")
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        if value:
            try:
                return max(0, int(email.utils.parsedate_to_datetime(value).timestamp() - time.time()) + 1)
            except (TypeError, ValueError, OverflowError):
                pass
    return 0


def capacity(error):
    return error.status == 500 and error.code == "InternalError" and bool(
        re.match(r"out of (?:host )?capacity\b", (error.message or "").strip(), re.I)
    )


def oci_call(method, *args, launch=False, **kwargs):
    try:
        return method(*args, retry_strategy=RETRY, **kwargs)
    except oci.exceptions.ServiceError as error:
        if launch and capacity(error):
            raise DeniedCapacity from None
        if launch and error.status == 429 and error.code == "TooManyRequests":
            raise RejectedThrottle(retry_after(error.headers)) from None
        if error.status in TEMPORARY:
            raise Pause(retry_after(error.headers)) from None
        code = error.code if error.code in PUBLIC_CODES else "unclassified"
        raise Stop(f"OCI {method.__name__}: HTTP {error.status} ({code}).") from None
    except (oci.exceptions.RequestException, TimeoutError, ConnectionError):
        raise Pause from None


def items(method, *args, **kwargs):
    page = None
    while True:
        response = oci_call(method, *args, **kwargs, **({"page": page} if page else {}))
        yield from response.data
        page = response.headers.get("opc-next-page")
        if not page:
            return


class State:
    """Serialize via workflow concurrency; store only non-secret data on GitHub."""

    def __init__(self):
        self.repo = env("GITHUB_REPOSITORY", r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
        self.token = env("GITHUB_TOKEN", r"[A-Za-z0-9_.-]+")
        self.issue = "/issues/" + env("OCI_STATE_ISSUE", r"[1-9][0-9]*")
        self.opener = build_opener(NoRedirect())

    def api(self, method, path, body=None):
        request = Request(
            f"https://api.github.com/repos/{self.repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        try:
            with self.opener.open(request, timeout=7) as response:
                return json.load(response) if response.status != 204 else None
        except HTTPError as error:
            raise Stop(f"GitHub API {method}: HTTP {error.code}; запись состояния не подтверждена.") from None
        except (URLError, TimeoutError):
            raise Stop(f"GitHub API {method}: нет ответа; запись состояния не подтверждена.") from None

    def read(self):
        issue = self.api("GET", self.issue)
        if issue["state"] != "open" or "pull_request" in issue:
            raise Stop("Служебный GitHub Issue закрыт или неверно настроен.")
        match = re.fullmatch(re.escape(STATE_PREFIX) + r"<!-- (\{[^\n]*\}) -->\s*", issue["body"] or "")
        if not match:
            raise Stop("Служебное состояние отсутствует или испорчено.")
        state = json.loads(match[1])
        if state.get("phase") not in {"idle", "pending", "accepted", "success", "error"}:
            raise Stop("Неизвестное состояние: создавать VPS нельзя.")
        return state

    def write(self, state):
        body = STATE_PREFIX + f"<!-- {json.dumps(state, ensure_ascii=True, separators=(',', ':'))} -->"
        if self.api("PATCH", self.issue, {"body": body}).get("body") != body:
            raise Stop("GitHub не подтвердил точное сохранение состояния.")
        return state

    def notify_and_disable(self, state):
        run = env("GITHUB_RUN_ID", r"[0-9]+")
        marker = f"<!-- oracle-vm-result:{state['phase']}:{state['at']} -->"
        try:
            # Only the GitHub Actions bot's comments can satisfy the marker.
            comments = self.api("GET", self.issue + "/comments?per_page=100")
            notified = any(c["user"]["login"] == "github-actions[bot]" and
                           (c.get("body") or "").endswith(marker) for c in comments)
            if not notified:
                owner = self.repo.split("/")[0]
                body = (f"@{owner} {state['message']}\n\n"
                        f"[Лог запуска](https://github.com/{self.repo}/actions/runs/{run})\n\n{marker}")
                self.api("POST", self.issue + "/comments", {"body": body})
        except Stop:
            # Keep the durable terminal state. Next tick retries this notification, never OCI.
            log("Не удалось доставить уведомление GitHub; следующий запуск повторит только уведомление.")
            raise
        self.api("PUT", f"/actions/workflows/{WORKFLOW}/disable")


class Cloud:
    def __init__(self):
        self.root = env("OCI_TENANCY", r"ocid1\.tenancy\.oc1\.\.[a-z0-9]+")
        self.subnet = env("OCI_SUBNET_OCID", r"ocid1\.subnet\.oc1\.(?:eu-frankfurt-1|fra)\.[a-z0-9]+")
        key = env("SSH_PUBLIC_KEY", r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+={0,2}(?: [^\r\n]*)?")
        try:
            algorithm, encoded, *_ = key.split()
            blob = base64.b64decode(encoded, validate=True)
            if len(blob) < 4 + len(algorithm) or blob[:4] != len(algorithm).to_bytes(4, "big") \
                    or blob[4:4 + len(algorithm)] != algorithm.encode():
                raise ValueError
        except ValueError:
            raise Stop("SSH_PUBLIC_KEY должен содержать корректный открытый SSH-ключ.") from None
        self.key = f"{algorithm} {encoded}"
        config = {
            "tenancy": self.root, "region": REGION,
            "user": env("OCI_USER", r"ocid1\.user\.oc1\.\.[a-z0-9]+"),
            "fingerprint": env("OCI_FINGERPRINT", r"(?:[0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}"),
            "key_content": env("OCI_API_KEY", r"-----BEGIN (?:RSA )?PRIVATE KEY-----\s+[A-Za-z0-9+/=\s]+-----END (?:RSA )?PRIVATE KEY-----(?:\s+OCI_API_KEY)?"),
        }
        options = {"timeout": (4, 8), "retry_strategy": RETRY}
        try:
            self.identity = oci.identity.IdentityClient(config, **options)
            self.compute = oci.core.ComputeClient(config, **options)
            self.network = oci.core.VirtualNetworkClient(config, **options)
            self.storage = oci.core.BlockstorageClient(config, **options)
            self.limits = oci.limits.LimitsClient(config, **options)
        except (oci.exceptions.InvalidConfig, oci.exceptions.InvalidPrivateKey, ValueError):
            raise Stop("SDK OCI не смог загрузить ключ подписи API.") from None

    def domains(self):
        regions = list(items(self.identity.list_region_subscriptions, self.root))
        if [r.region_name for r in regions if r.is_home_region] != [REGION]:
            raise Stop("Франкфурт не подтверждён как домашний регион OCI.")
        ads = sorted({ad.name for ad in items(self.identity.list_availability_domains, self.root)})
        if len(ads) != 3:
            raise Stop("OCI не вернул три Availability Domain во Франкфурте.")
        return ads

    def verify_network(self):
        subnet = oci_call(self.network.get_subnet, self.subnet).data
        vcn = oci_call(self.network.get_vcn, subnet.vcn_id).data
        if (subnet.compartment_id != self.root or vcn.compartment_id != self.root or
                subnet.display_name != SUBNET_NAME or vcn.display_name != VNC_NAME or
                subnet.lifecycle_state != "AVAILABLE" or vcn.lifecycle_state != "AVAILABLE" or
                subnet.prohibit_public_ip_on_vnic is not False or subnet.availability_domain):
            raise Stop("Нужна именно существующая публичная региональная подсеть в root и VCN opencode-vcn.")
        route = oci_call(self.network.get_route_table, subnet.route_table_id).data
        gateways = {r.network_entity_id for r in route.route_rules
                    if (r.destination or r.cidr_block) == "0.0.0.0/0" and
                    (r.network_entity_id or "").startswith("ocid1.internetgateway.")}
        if not any(g.lifecycle_state == "AVAILABLE" and g.is_enabled and g.vcn_id == vcn.id
                   for g in (oci_call(self.network.get_internet_gateway, i).data for i in gateways)):
            raise Stop("У подсети нет IPv4-маршрута по умолчанию через активный Internet Gateway.")

    def image(self):
        images = [i for i in items(self.compute.list_images, self.root, shape=SHAPE,
                                  operating_system="Canonical Ubuntu")
                  if i.lifecycle_state == "AVAILABLE" and not i.compartment_id and
                  IMAGE.fullmatch(i.display_name or "")]
        if not images:
            raise Stop("Не найден платформенный Canonical Ubuntu 24.04 Minimal ARM64 для A1. Другой образ не выбран.")
        return max(images, key=lambda i: (i.time_created, i.display_name)).id

    def existing(self):
        matches = [i for i in items(self.compute.list_instances, self.root)
                   if (i.freeform_tags or {}).get(TAG) == "v1" or
                   (i.display_name == NAME and i.lifecycle_state != "TERMINATED")]
        if len(matches) > 1:
            raise Stop("В root больше одного совпадения с Diana. Ничего не создаю.")
        return next(iter(matches), None)

    def free_inventory(self, ads):
        compartments = [self.root] + [
            c.id for c in items(self.identity.list_compartments, self.root,
                                compartment_id_in_subtree=True, access_level="ANY")
            if c.lifecycle_state != "DELETED"
        ]
        cpu = memory = disk = 0
        for cid in compartments:
            for instance in items(self.compute.list_instances, cid):
                if instance.shape != SHAPE or instance.lifecycle_state in DEAD:
                    continue
                config = instance.shape_config
                if not config or not config.ocpus or not config.memory_in_gbs:
                    raise Stop("Не удалось подтвердить параметры существующего A1.")
                cpu += config.ocpus
                memory += config.memory_in_gbs
            for volume in items(self.storage.list_volumes, compartment_id=cid):
                disk += self.volume_size(volume)
            for ad in ads:
                for volume in items(self.storage.list_boot_volumes, availability_domain=ad, compartment_id=cid):
                    disk += self.volume_size(volume)
        if cpu + OCPUS > MAX_OCPUS or memory + MEMORY > MAX_MEMORY or disk + DISK > MAX_DISK:
            raise Stop("С учётом ресурсов во всех compartments не хватает места в Always Free (2 OCPU / 12 ГБ / 200 ГБ).")
        log("Инвентаризация A1 и дисков: размер новой VM укладывается в лимиты Always Free.")

    @staticmethod
    def volume_size(volume):
        if volume.lifecycle_state in DEAD:
            return 0
        if not volume.size_in_gbs or volume.size_in_gbs < 0:
            raise Stop("Не удалось подтвердить размер существующего диска.")
        return volume.size_in_gbs

    def available_domains(self, ads):
        expected = {"standard-a1-core-count": 1, "standard-a1-memory-count": 6}
        for entry in items(self.limits.list_limit_values, self.root, "compute", scope_type="REGION"):
            for resource, amount in (("core", OCPUS), ("memory", MEMORY)):
                if entry.name == f"standard-a1-{resource}-regional-count":
                    limit = oci_call(self.limits.get_resource_availability, "compute", entry.name, self.root).data
                    if limit.available is None or limit.available < amount:
                        raise Stop("Недостаточная или неизвестная региональная квота A1.")
        allowed = []
        for ad in ads:
            enough = True
            for limit, minimum in expected.items():
                r = oci_call(self.limits.get_resource_availability, "compute", limit, self.root,
                             availability_domain=ad).data
                if r.available is None:
                    raise Stop("OCI не подтвердил доступную квоту A1 в AD.")
                enough &= r.available >= minimum
            if enough:
                allowed.append(ad)
        if not allowed:
            raise Stop("Ни в одном AD не хватает квоты A1; это не ошибка физической ёмкости.")
        return allowed

    def preflight(self):
        ads = self.domains()
        self.verify_network()
        image = self.image()
        self.free_inventory(ads)
        return ads, self.available_domains(ads), image

    def details(self, ad, image):
        model = oci.core.models
        return model.LaunchInstanceDetails(
            availability_domain=ad, compartment_id=self.root, display_name=NAME, shape=SHAPE,
            shape_config=model.LaunchInstanceShapeConfigDetails(ocpus=OCPUS, memory_in_gbs=MEMORY),
            source_details=model.InstanceSourceViaImageDetails(
                image_id=image, boot_volume_size_in_gbs=DISK, boot_volume_vpus_per_gb=10),
            create_vnic_details=model.CreateVnicDetails(subnet_id=self.subnet, assign_public_ip=True),
            metadata={"ssh_authorized_keys": self.key},
            freeform_tags={TAG: "v1"},
        )

    def ready(self, instance):
        if ((instance.freeform_tags or {}).get(TAG) != "v1" or instance.display_name != NAME or
                instance.shape != SHAPE or not instance.shape_config or
                (instance.shape_config.ocpus, instance.shape_config.memory_in_gbs) != (OCPUS, MEMORY)):
            raise Stop("Имя Diana уже занято или параметры VM не совпадают. Проверьте OCI Console.")
        if instance.lifecycle_state in {"PROVISIONING", "STARTING", "CREATING_IMAGE"}:
            return False
        if instance.lifecycle_state != "RUNNING":
            raise Stop("Diana существует, но не запущена. Автоматического пересоздания не будет.")
        for attachment in items(self.compute.list_vnic_attachments, self.root, instance_id=instance.id):
            if attachment.lifecycle_state != "ATTACHED":
                continue
            vnic = oci_call(self.network.get_vnic, attachment.vnic_id).data
            if vnic.is_primary and vnic.subnet_id == self.subnet and vnic.public_ip:
                return ipaddress.ip_address(vnic.public_ip).version == 4
        return False


def timestamp():
    return int(time.time())


def write_idle(store, state, seconds=0):
    delays = min(4, state.get("delays", 0) + 1) if seconds else 0
    return store.write({"phase": "idle", "delays": delays,
                        "next": timestamp() + max(seconds, 1800 * (2 ** (delays - 1))) if delays else 0})


def terminal(store, phase, message):
    return store.write({"phase": phase, "at": timestamp(), "message": message})


def payload_proof(details, nonce):
    payload = json.dumps(oci.util.to_dict(details), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{nonce}:{payload}".encode()).hexdigest()


def observe(store, state, cloud, instance):
    now = timestamp()
    if state["phase"] != "accepted":
        state = store.write({"phase": "accepted", "at": now})
    if cloud.ready(instance):
        return terminal(store, "success", "Diana запущена и получила публичный IPv4. "
                        "Адрес: Oracle Console → Frankfurt → Compute → Instances → Diana. Пользователь SSH: `ubuntu`.")
    if now - state["at"] >= WINDOW:
        raise Stop("Diana не стала RUNNING с публичным IPv4. Проверьте OCI Console; повторного создания нет.")
    log("Diana существует; жду RUNNING и публичный IPv4 без новых LaunchInstance.")
    return state


def run_pass(store, state, cloud):
    phase = state["phase"]
    if state.get("next", 0) > timestamp():
        log("Действует backoff; пропускаю этот запуск.")
        return state
    found = cloud.existing()
    if found:
        return observe(store, state, cloud, found)
    if phase == "accepted":
        if timestamp() - state["at"] >= WINDOW:
            raise Stop("OCI принял запрос, но Diana не появилась. Новых запросов на создание не будет.")
        return state
    if phase == "pending" and timestamp() - state["at"] >= WINDOW:
        raise Stop("Результат предыдущего LaunchInstance неизвестен; безопасное окно повтора истекло.")
    ads, allowed, image = cloud.preflight()
    if phase == "pending":
        # Reconstruct the same request, never cross over to another domain while it is uncertain.
        if state["ad"] not in range(len(ads)) or ads[state["ad"]] not in allowed:
            raise Stop("Изменились доступные AD или квоты для неподтверждённого запроса.")
        order = [state["ad"]]
    else:
        start = (int(time.time()) // 1800) % len(ads)
        order = [(start + offset) % len(ads) for offset in range(len(ads))]
    attempted = 0
    for index in order:
        ad = ads[index]
        if ad not in allowed:
            log(f"AD #{index + 1}: пропущен из-за квоты, не из-за ёмкости хостов.")
            continue
        if attempted:
            time.sleep(random.uniform(3, 6))
            found = cloud.existing()
            if found:
                return observe(store, state, cloud, found)
        attempted += 1
        replay = phase == "pending"
        details = cloud.details(ad, image)
        if replay:
            if payload_proof(details, state["nonce"]) != state["proof"]:
                raise Stop("Параметры предыдущего LaunchInstance изменились; другой запрос небезопасен.")
        else:
            nonce = uuid.uuid4().hex
            state = store.write({"phase": "pending", "at": timestamp(), "ad": index,
                                 "nonce": nonce, "proof": payload_proof(details, nonce),
                                 "delays": state.get("delays", 0)})
        log(f"AD #{index + 1}: LaunchInstance.")
        token = hashlib.sha256(f"{cloud.root}:{state['nonce']}".encode()).hexdigest()
        try:
            instance = oci_call(cloud.compute.launch_instance, details, launch=True,
                                opc_retry_token=token).data
        except DeniedCapacity:
            log(f"AD #{index + 1}: Out of host capacity.")
            state = write_idle(store, state)
        except RejectedThrottle as error:
            log("OCI ограничивает частоту запросов; откладываю запуск.")
            if not replay:
                return write_idle(store, state, max(1800, error.seconds))
            return defer_pending(store, state, error.seconds)
        except Pause as error:
            log("Результат LaunchInstance не подтверждён; следующий запуск проверит OCI и сохранит тот же токен.")
            return defer_pending(store, state, error.seconds)
        else:
            # Persist acceptance before any further OCI calls, even if data is missing.
            state = store.write({"phase": "accepted", "at": timestamp()})
            return observe(store, state, cloud, instance) if instance is not None else state
    return state


def defer_pending(store, state, seconds):
    delays = min(4, state.get("delays", 0) + 1)
    deadline = state["at"] + WINDOW
    wait = max(seconds, 1800 * (2 ** (delays - 1)))
    return store.write(dict(state, delays=delays, next=min(deadline, timestamp() + wait)))


def main():
    check = os.environ.get("OCI_CHECK_ONLY") == "true"
    if check:
        if os.environ.get("OCI_STATE_ISSUE"):
            State().read()
            log("Служебное состояние GitHub доступно.")
        cloud = Cloud()
        existing = cloud.existing()
        if existing:
            log("В root уже есть Diana или ресурс с меткой автоматизации. Проверьте OCI Console.")
        else:
            _, allowed, _ = cloud.preflight()
            log(f"Проверка без записи успешна: квота A1 доступна в {len(allowed)} из 3 AD. Физическая ёмкость не проверялась.")
        return 0
    if os.environ.get("OCI_MODE") != "launch-free-only":
        raise Stop("Создание отключено: сначала проверьте Always Free в Oracle Console.")
    store = State()
    state = store.read()
    if state["phase"] not in {"success", "error"}:
        try:
            state = run_pass(store, state, Cloud())
        except Pause as error:
            log("Временная ошибка чтения OCI; LaunchInstance в этом запуске больше не вызывается.")
            # Re-read: LaunchInstance could have succeeded before a later read failed.
            state = store.read()
            if state["phase"] not in {"success", "error"}:
                store.write(dict(state, next=timestamp() + max(1800, error.seconds)))
            return 0
        except Stop as error:
            state = terminal(store, "error", f"Автоматизация остановлена. {error}")
        except Exception as error:
            state = terminal(store, "error", f"Автоматизация остановлена. Неожиданная ошибка: {type(error).__name__}.")
    if state["phase"] in {"success", "error"}:
        log(state["message"])
        store.notify_and_disable(state)
        return int(state["phase"] == "error")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as error:
        log(f"Остановка: {error}")
    except Exception as error:
        log(f"Остановка: {type(error).__name__}.")
    sys.exit(1)
