import datetime
import json
import os
import random
import time
import urllib.request
import oci

INSTANCE_NAME = os.environ.get("INSTANCE_NAME", "arm-server").strip()
TARGET_OCPUS = float(os.environ.get("TARGET_OCPUS", "4"))
TARGET_MEMORY_GB = float(os.environ.get("TARGET_MEMORY_GB", "24"))
RETRY_INTERVAL = int(os.environ.get("RETRY_INTERVAL", "20"))
JITTER_SECONDS = int(os.environ.get("JITTER_SECONDS", "10"))
RATE_LIMIT_BACKOFF = int(os.environ.get("RATE_LIMIT_BACKOFF", "90"))
# 可选：单次 GitHub Actions 运行最大秒数（0 表示不限制；建议在 workflow 里设为 18000=5小时，避免 6 小时强杀报红）
MAX_RUNTIME_SECONDS = int(os.environ.get("MAX_RUNTIME_SECONDS", "0"))
SHAPE = "VM.Standard.A1.Flex"


def log(msg: str) -> None:
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def load_oci_config():
    env_keys = ("OCI_USER", "OCI_FINGERPRINT", "OCI_TENANCY", "OCI_REGION", "OCI_PRIVATE_KEY")
    if all(os.environ.get(k) for k in env_keys):
        private_key = os.environ["OCI_PRIVATE_KEY"]
        if "\\n" in private_key and "\n" not in private_key:
            private_key = private_key.replace("\\n", "\n")
        cfg = {
            "user": os.environ["OCI_USER"].strip(),
            "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
            "tenancy": os.environ["OCI_TENANCY"].strip(),
            "region": os.environ["OCI_REGION"].strip(),
            "key_content": private_key,
        }
        oci.config.validate_config(cfg)
        return cfg
    return oci.config.from_file()


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            log(f"Telegram 通知已发送 (HTTP {resp.status})")
    except Exception as e:
        log(f"⚠️ Telegram 通知发送失败: {e}")


def find_target_instance(compute, compartment_id):
    retry = oci.retry.DEFAULT_RETRY_STRATEGY
    env_id = os.environ.get("OCI_INSTANCE_ID", "").strip()
    if env_id:
        return compute.get_instance(env_id, retry_strategy=retry).data

    instances = compute.list_instances(compartment_id, retry_strategy=retry).data
    arms = [
        i for i in instances
        if i.shape == SHAPE and i.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]
    for i in arms:
        if i.display_name == INSTANCE_NAME:
            return i
    if len(arms) == 1:
        return arms[0]
    raise SystemExit("未找到目标 ARM 实例。")


def wait_for_resize_completion(compute, instance_id, timeout_seconds=360):
    log(f"扩容请求已被接受，等待实例升配并回到 RUNNING (最长 {timeout_seconds}s)...")
    deadline = time.monotonic() + timeout_seconds
    time.sleep(10)
    while time.monotonic() < deadline:
        try:
            inst = compute.get_instance(instance_id).data
            cur_cpu = float(getattr(inst.shape_config, "ocpus", 0) or 0)
            cur_mem = float(getattr(inst.shape_config, "memory_in_gbs", 0) or 0)
            log(f"当前状态: {inst.lifecycle_state} | 规格: {cur_cpu:g}C / {cur_mem:g}G")
            if inst.lifecycle_state == "RUNNING" and cur_cpu >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_GB:
                return True, inst
            if inst.lifecycle_state == "RUNNING" and time.monotonic() > deadline - (timeout_seconds - 90):
                return False, inst
        except Exception as e:
            log(f"⚠️ 轮询状态临时异常: {e}")
        time.sleep(10)

    inst = compute.get_instance(instance_id).data
    cur_cpu = float(getattr(inst.shape_config, "ocpus", 0) or 0)
    cur_mem = float(getattr(inst.shape_config, "memory_in_gbs", 0) or 0)
    return (cur_cpu >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_GB), inst


def main():
    start_ts = time.monotonic()
    config = load_oci_config()
    compute = oci.core.ComputeClient(config)
    inst = find_target_instance(compute, config["tenancy"])

    cur_cpu = float(getattr(inst.shape_config, "ocpus", 0) or 0)
    cur_mem = float(getattr(inst.shape_config, "memory_in_gbs", 0) or 0)

    log(f"Target: {inst.display_name} ({cur_cpu:g}C / {cur_mem:g}G -> {TARGET_OCPUS:g}C / {TARGET_MEMORY_GB:g}G)")
    log(f"State : {inst.lifecycle_state} | FD: {inst.fault_domain} | Region: {config.get('region')}")

    if cur_cpu >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_GB:
        log(f"✅ 实例已达到目标规格 ({cur_cpu:g}C / {cur_mem:g}G)，无需扩容！")
        return

    update_details = oci.core.models.UpdateInstanceDetails(
        shape=SHAPE,
        shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
            ocpus=TARGET_OCPUS,
            memory_in_gbs=TARGET_MEMORY_GB,
        ),
    )

    attempt = 0
    consecutive_429 = 0

    while True:
        if MAX_RUNTIME_SECONDS > 0 and (time.monotonic() - start_ts) >= MAX_RUNTIME_SECONDS:
            log(f"⏱️ 已达本次运行上限 ({MAX_RUNTIME_SECONDS}s)，正常退出，等待下次定时触发。")
            return

        attempt += 1
        log(f"Attempt #{attempt} 尝试原地扩容 {inst.display_name} ({cur_cpu:g}C/{cur_mem:g}G -> {TARGET_OCPUS:g}C/{TARGET_MEMORY_GB:g}G)...")

        try:
            resp = compute.update_instance(
                instance_id=inst.id,
                update_instance_details=update_details,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            consecutive_429 = 0
            log(f"🎉 OCI 已接受扩容请求！(State: {resp.data.lifecycle_state})")

            ok, final_inst = wait_for_resize_completion(compute, inst.id)
            f_cpu = float(getattr(final_inst.shape_config, "ocpus", 0) or 0)
            f_mem = float(getattr(final_inst.shape_config, "memory_in_gbs", 0) or 0)
            if ok:
                msg = (
                    f"🎉 OCI {final_inst.display_name} 原地扩容成功！\n"
                    f"规格: {f_cpu:g} OCPU / {f_mem:g} GB\n"
                    f"状态: {final_inst.lifecycle_state}"
                )
                log(msg)
                send_telegram(msg)
                return
            else:
                log(f"⚠️ 扩容暂未生效 (当前 {f_cpu:g}C/{f_mem:g}G, {final_inst.lifecycle_state})，继续重试...")

        except oci.exceptions.ServiceError as e:
            msg = str(e.message or "")
            code = getattr(e, "code", "") or ""
            if e.status == 500 and ("capacity" in msg.lower() or "capacity" in code.lower() or code.lower() == "internalerror"):
                consecutive_429 = 0
                log("❌ Out of host capacity，暂无扩容库存。")
            elif e.status == 429 or code.lower() == "toomanyrequests":
                consecutive_429 += 1
                wait_sec = min(RATE_LIMIT_BACKOFF * consecutive_429, 600)
                log(f"⚠️ 触发 API 限流 (429)，退避等待 {wait_sec} 秒...")
                time.sleep(wait_sec)
                continue
            elif e.status == 409:
                log(f"⚠️ 实例正在执行其他操作 (409 Conflict): {msg}，等待 20 秒后核查规格...")
                time.sleep(20)
                try:
                    check = compute.get_instance(inst.id).data
                    c_cpu = float(getattr(check.shape_config, "ocpus", 0) or 0)
                    c_mem = float(getattr(check.shape_config, "memory_in_gbs", 0) or 0)
                    if c_cpu >= TARGET_OCPUS and c_mem >= TARGET_MEMORY_GB:
                        log(f"🎉 检测到实例已升配至 {c_cpu:g}C / {c_mem:g}G！")
                        return
                except Exception:
                    pass
                continue
            elif e.status in (502, 503, 504):
                log(f"⚠️ OCI 服务端临时不可用 ({e.status} {code}): {msg}")
            else:
                raise SystemExit(f"🛑 致命 API 错误 ({e.status} {code}): {msg}")

        except Exception as e:
            log(f"⚠️ 临时异常: {type(e).__name__}: {e}")

        sleep_sec = RETRY_INTERVAL + random.randint(0, max(0, JITTER_SECONDS))
        log(f"等待 {sleep_sec} 秒后重试...")
        time.sleep(sleep_sec)


if __name__ == "__main__":
    main()
