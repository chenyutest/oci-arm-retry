import datetime
import os
import time
import oci

INSTANCE_NAME = "arm-server"
RETRY_INTERVAL = 90
FD_SWITCH_DELAY = 5
ALL_FAULT_DOMAINS = ["FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3"]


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


def find_target_instance(compute, compartment_id):
    retry = oci.retry.DEFAULT_RETRY_STRATEGY
    env_id = os.environ.get("OCI_INSTANCE_ID", "").strip()
    if env_id:
        return compute.get_instance(env_id, retry_strategy=retry).data

    instances = compute.list_instances(compartment_id, retry_strategy=retry).data
    arms = [
        i for i in instances
        if i.shape == "VM.Standard.A1.Flex" and i.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]
    for i in arms:
        if i.display_name == INSTANCE_NAME:
            return i
    if len(arms) == 1:
        return arms[0]
    raise SystemExit("未找到目标 ARM 实例。")


def main():
    config = load_oci_config()
    compute = oci.core.ComputeClient(config)
    inst = find_target_instance(compute, config["tenancy"])

    print(f"Target: {inst.display_name} ({inst.shape_config.ocpus:g}C / {inst.shape_config.memory_in_gbs:g}G)")
    print(f"State : {inst.lifecycle_state} | FD: {inst.fault_domain}")

    attempt = 0
    while True:
        attempt += 1
        inst = compute.get_instance(inst.id).data
        if inst.lifecycle_state in ("RUNNING", "STARTING"):
            print(f"✅ 实例已处于 {inst.lifecycle_state} 状态 (FD: {inst.fault_domain})！")
            return

        cur_fd = inst.fault_domain
        fd_order = ([cur_fd] if cur_fd else []) + [fd for fd in ALL_FAULT_DOMAINS if fd != cur_fd]

        for idx, fd in enumerate(fd_order):
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{now}] Attempt #{attempt} ({fd}) 尝试启动 {inst.display_name}...")
            try:
                if fd != cur_fd:
                    compute.update_instance(
                        instance_id=inst.id,
                        update_instance_details=oci.core.models.UpdateInstanceDetails(fault_domain=fd),
                    )
                    cur_fd = fd
                    time.sleep(3)

                res = compute.instance_action(instance_id=inst.id, action="START").data
                print(f"✅ 启动成功！State: {res.lifecycle_state} | FD: {res.fault_domain}")
                return
            except oci.exceptions.ServiceError as e:
                msg = str(e.message)
                code = getattr(e, "code", "") or ""
                if "capacity" in msg.lower() or "capacity" in code.lower():
                    print(f"❌ [{fd}] Out of host capacity，换下一个容错域...")
                elif e.status in (429, 409, 500, 502, 503, 504):
                    print(f"⚠️ 暂时性错误 ({e.status} {code}): {msg}")
                else:
                    raise SystemExit(f"🛑 致命 API 错误 ({e.status} {code}): {msg}")
            except Exception as e:
                print(f"⚠️ 临时异常: {type(e).__name__}: {e}")

            if idx < len(fd_order) - 1:
                time.sleep(FD_SWITCH_DELAY)

        time.sleep(RETRY_INTERVAL)


if __name__ == "__main__":
    main()
