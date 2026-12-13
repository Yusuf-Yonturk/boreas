// SPDX-License-Identifier: GPL-2.0-only
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/acpi.h>
#include <linux/build_bug.h>
#include <linux/capability.h>
#include <linux/delay.h>
#include <linux/fs.h>
#include <linux/init.h>
#include <linux/ioctl.h>
#include <linux/kernel.h>
#include <linux/ktime.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/types.h>
#include <linux/uaccess.h>
#include <linux/version.h>

#include <asm/processor.h>
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 16, 0)
#include <asm/amd/node.h>
#else
#include <asm/amd_nb.h>
#endif

#define BOREAS_SMU_ABI		2
#define BOREAS_SMU_GET_VERSION	1
#define BOREAS_SMU_SET_TCTL	2
/*
 * CPU tuning (power limits and Curve Optimizer). Only on the CPUs marked .tuning in
 * boreas_smu_cpus; elsewhere these ops return EOPNOTSUPP. An unknown op stays EINVAL,
 * so the service can tell an older module (EINVAL) from an unsupported CPU.
 */
#define BOREAS_SMU_GET_CAPS	3
#define BOREAS_SMU_SET_LIMIT	4
#define BOREAS_SMU_SET_CO_ALL	5
#define BOREAS_SMU_GET_CO	6

#define BOREAS_SMU_CAP_LIMITS	0x1
#define BOREAS_SMU_CAP_CO	0x2
#define BOREAS_SMU_CAP_CO_READ	0x4
#define BOREAS_SMU_CAP_PROBED	0x8

/* SET_LIMIT kinds, in reserved[0]; the value in arg, in the unit of the name */
enum boreas_smu_limit {
	BOREAS_LIMIT_STAPM_MW = 1,
	BOREAS_LIMIT_FAST_MW = 2,
	BOREAS_LIMIT_SLOW_MW = 3,
	BOREAS_LIMIT_STAPM_TIME_S = 4,
	BOREAS_LIMIT_SLOW_TIME_S = 5,
	BOREAS_LIMIT_TDC_MA = 6,
	BOREAS_LIMIT_KINDS
};

/*
 * The widest value the module passes on, whoever asks: even root cannot send an absurd
 * limit. The service keeps its own, narrower ranges (boreas/ryzen.py LIMIT_KINDS).
 */
static const struct boreas_smu_range {
	u32 lo;
	u32 hi;
} boreas_smu_limit_range[BOREAS_LIMIT_KINDS] = {
	[BOREAS_LIMIT_STAPM_MW] = { 5000, 200000 },
	[BOREAS_LIMIT_FAST_MW] = { 5000, 200000 },
	[BOREAS_LIMIT_SLOW_MW] = { 5000, 200000 },
	[BOREAS_LIMIT_STAPM_TIME_S] = { 1, 3600 },
	[BOREAS_LIMIT_SLOW_TIME_S] = { 1, 3600 },
	[BOREAS_LIMIT_TDC_MA] = { 20000, 250000 },
};

/* Curve Optimizer all-core margin: only lowers the voltage */
#define BOREAS_SMU_CO_MIN	(-30)
#define BOREAS_SMU_CO_MAX	0
#define BOREAS_SMU_VERSION_CMD	0x02
#define BOREAS_SMU_OK		0x01
#define BOREAS_SMU_BUSY		0xfc
#define BOREAS_SMU_TIMEOUT_MS	200
/*
 * Once our command is written, the BIOS must not get the mailbox back before the
 * reply: its A018 method clears the response and writes without a ready-check.
 * So the reply wait is long, and a mailbox that never answers is not used again.
 */
#define BOREAS_SMU_REPLY_TIMEOUT_MS 5000
#define BOREAS_SMU_ACPI_TIMEOUT_MS 500
/*
 * Shortest time between two commands, whoever asks. The service re-writes the
 * ceiling every 100 ms at most; anything faster only widens the window in which
 * a BIOS without a mailbox lock can collide with us.
 */
#define BOREAS_SMU_MIN_INTERVAL_MS 50
#define BOREAS_SMU_ACPI_PATH	"\\_SB.AM00"

struct boreas_smu_req {
	__u32 abi;
	__u32 op;
	__u32 arg;
	__u32 status;
	__u32 result;
	__u32 reserved[3];
};

#define BOREAS_SMU_IOC _IOWR('B', 0x74, struct boreas_smu_req)

struct boreas_smu_group {
	const char *name;
	u32 tctl_cmd;
	u32 command;
	u32 response;
	u32 argument0;
	/*
	 * The BIOS of this family writes the MP1 mailbox without any AML mutex
	 * (TUF A15 FA506QM, Cezanne: AMD's SSDT reaches the mailbox through
	 * BankFields and no method around it acquires a mutex). Without
	 * \_SB.AM00 there is no lock to share, and the module uses its local
	 * lock only, as RyzenAdj and ryzen_smu do.
	 */
	bool no_bios_lock;
	/*
	 * SET_LIMIT: the MP1 command for each kind, 0 = not offered. From RyzenAdj
	 * lib/api.c (set_stapm_limit, set_fast_limit, set_slow_limit, set_stapm_time,
	 * set_slow_time, set_vrm_current), FAM_DRAGONRANGE cases.
	 */
	u32 limit_cmd[BOREAS_LIMIT_KINDS];
	/*
	 * Curve Optimizer on the PSMU mailbox (RyzenAdj lib/nb_smu_ops.c
	 * PSMU_C2PMSG_*_2, set_coall 0x7); the read command GetDldoPsmMargin 0xD5
	 * from ZenStates-Core via g-helper-linux RyzenSmu.cs. 0 = no PSMU.
	 */
	u32 psmu_command;
	u32 psmu_response;
	u32 psmu_argument0;
	u32 co_set_all_cmd;
	u32 co_get_cmd;
};

enum boreas_smu_group_id {
	BOREAS_GROUP_A,
	BOREAS_GROUP_B,
	BOREAS_GROUP_C,
	BOREAS_GROUP_D,
	BOREAS_GROUP_E,
};

static const struct boreas_smu_group boreas_smu_groups[] = {
	[BOREAS_GROUP_A] = {
		.name = "Raven/Picasso/Dali",
		.tctl_cmd = 0x1f,
		.command = 0x03b10528,
		.response = 0x03b10564,
		.argument0 = 0x03b10998,
	},
	[BOREAS_GROUP_B] = {
		.name = "Renoir/Lucienne/Cezanne",
		.tctl_cmd = 0x19,
		.command = 0x03b10528,
		.response = 0x03b10564,
		.argument0 = 0x03b10998,
		.no_bios_lock = true,
	},
	[BOREAS_GROUP_C] = {
		.name = "VanGogh/Mendocino/Rembrandt/Phoenix/HawkPoint",
		.tctl_cmd = 0x19,
		.command = 0x03b10528,
		.response = 0x03b10578,
		.argument0 = 0x03b10998,
	},
	[BOREAS_GROUP_D] = {
		.name = "DragonRange/Raphael/FireRange/GraniteRidge",
		.tctl_cmd = 0x3f,
		.command = 0x03b10530,
		.response = 0x03b1057c,
		.argument0 = 0x03b109c4,
		.limit_cmd = {
			[BOREAS_LIMIT_STAPM_MW] = 0x4f,
			[BOREAS_LIMIT_FAST_MW] = 0x3e,
			[BOREAS_LIMIT_SLOW_MW] = 0x5f,
			[BOREAS_LIMIT_STAPM_TIME_S] = 0x4e,
			[BOREAS_LIMIT_SLOW_TIME_S] = 0x60,
			[BOREAS_LIMIT_TDC_MA] = 0x3c,
		},
		.psmu_command = 0x03b10524,
		.psmu_response = 0x03b10570,
		.psmu_argument0 = 0x03b10a40,
		.co_set_all_cmd = 0x07,
		.co_get_cmd = 0xd5,
	},
	[BOREAS_GROUP_E] = {
		.name = "StrixPoint/Krackan/StrixHalo",
		.tctl_cmd = 0x19,
		.command = 0x03b10928,
		.response = 0x03b10978,
		.argument0 = 0x03b10998,
	},
};

static const struct boreas_smu_cpu {
	u8 family;
	u8 model;
	enum boreas_smu_group_id group;
	/*
	 * CPU tuning offered: only where the group's commands were checked against
	 * this exact family/model (Dragon Range / Raphael). Fire Range / Granite
	 * Ridge share group D in RyzenAdj but nobody has run them with this module.
	 */
	bool tuning;
} boreas_smu_cpus[] = {
	{ 0x17, 0x11, BOREAS_GROUP_A },
	{ 0x17, 0x18, BOREAS_GROUP_A },
	{ 0x17, 0x20, BOREAS_GROUP_A },
	{ 0x17, 0x60, BOREAS_GROUP_B },
	{ 0x17, 0x68, BOREAS_GROUP_B },
	{ 0x19, 0x50, BOREAS_GROUP_B },
	{ 0x17, 0x90, BOREAS_GROUP_C },
	{ 0x17, 0x91, BOREAS_GROUP_C },
	{ 0x17, 0xa0, BOREAS_GROUP_C },
	{ 0x19, 0x40, BOREAS_GROUP_C },
	{ 0x19, 0x44, BOREAS_GROUP_C },
	{ 0x19, 0x74, BOREAS_GROUP_C },
	{ 0x19, 0x75, BOREAS_GROUP_C },
	{ 0x19, 0x78, BOREAS_GROUP_C },
	{ 0x19, 0x7c, BOREAS_GROUP_C },
	{ 0x19, 0x61, BOREAS_GROUP_D, true },
	{ 0x1a, 0x44, BOREAS_GROUP_D },
	{ 0x1a, 0x20, BOREAS_GROUP_E },
	{ 0x1a, 0x24, BOREAS_GROUP_E },
	{ 0x1a, 0x60, BOREAS_GROUP_E },
	{ 0x1a, 0x68, BOREAS_GROUP_E },
	{ 0x1a, 0x70, BOREAS_GROUP_E },
};

static const struct boreas_smu_group *boreas_smu_group;
static bool boreas_smu_tuning;
static acpi_handle boreas_smu_acpi_mutex;
static DEFINE_MUTEX(boreas_smu_mutex);
static DEFINE_MUTEX(boreas_smu_probe_mutex);

static ktime_t boreas_smu_next_cmd;

static int boreas_smu_lock(void)
{
	acpi_status status;
	s64 wait_us;

	/*
	 * Our own callers queue here first, so the ACPI timeout below measures the
	 * BIOS alone: a second caller is never refused because the first one is
	 * still waiting for its reply. The pacing sleep is also done before the
	 * BIOS mutex is taken, not while holding it.
	 */
	mutex_lock(&boreas_smu_mutex);

	wait_us = ktime_us_delta(boreas_smu_next_cmd, ktime_get());
	if (wait_us > 0)
		usleep_range(wait_us, wait_us + 500);

	/* A018 uses this AML mutex for the same MP1 mailbox. */
	if (boreas_smu_acpi_mutex) {
		status = acpi_acquire_mutex(boreas_smu_acpi_mutex, NULL,
					    BOREAS_SMU_ACPI_TIMEOUT_MS);
		if (ACPI_FAILURE(status)) {
			mutex_unlock(&boreas_smu_mutex);
			return -EBUSY;
		}
	}

	return 0;
}

static void boreas_smu_unlock(void)
{
	if (boreas_smu_acpi_mutex)
		acpi_release_mutex(boreas_smu_acpi_mutex, NULL);
	mutex_unlock(&boreas_smu_mutex);
}

/*
 * One SMU mailbox. MP1 carries the ceiling and the limits, the PSMU the Curve
 * Optimizer. Each one is given up on its own: a PSMU that never answers must not
 * take the working ceiling with it. Both use the same locks and pacing (the BIOS
 * mutex too, which costs nothing and keeps rule 2 of docs/cpu-smu.md simple).
 */
struct boreas_smu_mailbox {
	u32 command;
	u32 response;
	u32 argument0;
	bool wedged;
};

static struct boreas_smu_mailbox boreas_smu_mp1;
static struct boreas_smu_mailbox boreas_smu_psmu;
/* 0 = not probed yet, 1 = the CPU answered a read-only CO query, -1 = it did not */
static int boreas_smu_co_state;

static int boreas_smu_poll(struct boreas_smu_mailbox *mb, u32 *response,
			   unsigned int timeout_ms)
{
	ktime_t deadline = ktime_add_ms(ktime_get(), timeout_ms);

	while (ktime_before(ktime_get(), deadline)) {
		if (amd_smn_read(0, mb->response, response))
			return -EIO;
		if (*response)
			return 0;
		usleep_range(500, 1000);
	}

	return -ETIMEDOUT;
}

static int boreas_smu_xfer(struct boreas_smu_mailbox *mb, u32 command,
			   u32 argument, u32 *status, u32 *result)
{
	u32 response;
	unsigned int i;
	int ret;

	ret = boreas_smu_lock();
	if (ret)
		return ret;

	if (mb->wedged) {
		ret = -EIO;
		goto out;
	}

	/* An unready mailbox must time out without any writes. */
	ret = boreas_smu_poll(mb, &response, BOREAS_SMU_TIMEOUT_MS);
	if (ret)
		goto out;

	if (amd_smn_write(0, mb->response, 0)) {
		ret = -EIO;
		goto out;
	}

	for (i = 0; i < 6; i++) {
		if (amd_smn_write(0, mb->argument0 + 4 * i,
				  i == 0 ? argument : 0)) {
			ret = -EIO;
			goto out;
		}
	}

	if (amd_smn_write(0, mb->command, command)) {
		ret = -EIO;
		goto out;
	}

	ret = boreas_smu_poll(mb, status, BOREAS_SMU_REPLY_TIMEOUT_MS);
	if (ret) {
		mb->wedged = true;
		pr_warn("no reply to command 0x%x within %u ms, mailbox not used again\n",
			command, BOREAS_SMU_REPLY_TIMEOUT_MS);
		goto out;
	}

	if (amd_smn_read(0, mb->argument0, result))
		ret = -EIO;
out:
	boreas_smu_next_cmd = ktime_add_ms(ktime_get(), BOREAS_SMU_MIN_INTERVAL_MS);
	boreas_smu_unlock();
	return ret;
}

static u32 boreas_smu_caps(void)
{
	u32 caps = 0;
	unsigned int kind;

	if (!boreas_smu_tuning)
		return 0;
	for (kind = 1; kind < BOREAS_LIMIT_KINDS; kind++)
		if (boreas_smu_group->limit_cmd[kind])
			caps |= BOREAS_SMU_CAP_LIMITS;
	if (boreas_smu_co_state)
		caps |= BOREAS_SMU_CAP_PROBED;
	/* a PSMU that stopped answering takes only the Curve Optimizer with it */
	if (boreas_smu_co_state > 0 && !READ_ONCE(boreas_smu_psmu.wedged))
		caps |= BOREAS_SMU_CAP_CO | BOREAS_SMU_CAP_CO_READ;
	return caps;
}

/*
 * Read-only: GetDldoPsmMargin on the first CCD, slot by slot until one answers OK
 * (which of the 8 slots are fused off on a 6-core CCD is not known). Run once, on the
 * service's first request after the user switched CPU tuning on, never at load: a
 * PSMU that does not answer costs one reply timeout and is not used again.
 */
static void boreas_smu_probe_co(void)
{
	u32 status = 0, result;
	unsigned int core;
	int ret = 0;

	mutex_lock(&boreas_smu_probe_mutex);
	if (boreas_smu_co_state || !boreas_smu_tuning ||
	    !boreas_smu_group->psmu_command) {
		if (!boreas_smu_co_state)
			boreas_smu_co_state = -1;
		mutex_unlock(&boreas_smu_probe_mutex);
		return;
	}
	boreas_smu_co_state = -1;
	for (core = 0; core < 8; core++) {
		ret = boreas_smu_xfer(&boreas_smu_psmu, boreas_smu_group->co_get_cmd,
				      core << 20, &status, &result);
		if (ret || (status != BOREAS_SMU_OK && status != 0xff))
			break;	/* no reply, or unknown command: no CO here */
		if (status == BOREAS_SMU_OK) {
			boreas_smu_co_state = 1;
			break;
		}
	}
	/* a PSMU that answered busy is as transient as the BIOS lock */
	if (!ret && status == BOREAS_SMU_BUSY)
		ret = -EBUSY;
	/*
	 * The BIOS holding its lock (-EBUSY) or a mailbox not ready yet (-ETIMEDOUT before
	 * anything was written, so not wedged) says nothing about the CPU: probe again on
	 * the next request instead of hiding the offset until the module is reloaded.
	 */
	if (ret == -EBUSY || (ret == -ETIMEDOUT && !boreas_smu_psmu.wedged)) {
		boreas_smu_co_state = 0;
		pr_info("CO probe deferred: %d\n", ret);
		mutex_unlock(&boreas_smu_probe_mutex);
		return;
	}
	if (boreas_smu_co_state > 0)
		pr_info("CO probe ok (slot %u)\n", core);
	else if (ret)
		pr_info("CO probe failed: %d\n", ret);
	else
		pr_info("CO probe failed (status 0x%x)\n", status);
	mutex_unlock(&boreas_smu_probe_mutex);
}

static long boreas_smu_ioctl(struct file *file, unsigned int cmd,
			     unsigned long arg)
{
	struct boreas_smu_req req;
	void __user *user_req = (void __user *)arg;
	struct boreas_smu_mailbox *mb = &boreas_smu_mp1;
	u32 command, argument, kind;
	bool sign_extend = false;
	s32 margin;
	int ret;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;
	if (cmd != BOREAS_SMU_IOC)
		return -ENOTTY;
	if (copy_from_user(&req, user_req, sizeof(req)))
		return -EFAULT;
	if (req.abi != BOREAS_SMU_ABI || req.reserved[1] || req.reserved[2])
		return -EINVAL;
	/* reserved[0] carries the kind of SET_LIMIT and nothing else */
	if (req.reserved[0] && req.op != BOREAS_SMU_SET_LIMIT)
		return -EINVAL;

	switch (req.op) {
	case BOREAS_SMU_GET_VERSION:
		if (req.arg)
			return -EINVAL;
		command = BOREAS_SMU_VERSION_CMD;
		argument = 1;
		break;
	case BOREAS_SMU_SET_TCTL:
		if (req.arg < 75 || req.arg > 96)
			return -EINVAL;
		command = boreas_smu_group->tctl_cmd;
		argument = req.arg;
		break;
	case BOREAS_SMU_GET_CAPS:
		if (req.arg > 1)
			return -EINVAL;
		/* arg 1: the service has CPU tuning switched on and asks for the CO probe */
		if (req.arg == 1)
			boreas_smu_probe_co();
		req.status = BOREAS_SMU_OK;
		req.result = boreas_smu_caps();
		if (copy_to_user(user_req, &req, sizeof(req)))
			return -EFAULT;
		return 0;
	case BOREAS_SMU_SET_LIMIT:
		kind = req.reserved[0];
		if (!boreas_smu_tuning || kind == 0 || kind >= BOREAS_LIMIT_KINDS ||
		    !boreas_smu_group->limit_cmd[kind])
			return -EOPNOTSUPP;
		if (req.arg < boreas_smu_limit_range[kind].lo ||
		    req.arg > boreas_smu_limit_range[kind].hi)
			return -ERANGE;
		command = boreas_smu_group->limit_cmd[kind];
		argument = req.arg;
		break;
	case BOREAS_SMU_SET_CO_ALL:
		if (!(boreas_smu_caps() & BOREAS_SMU_CAP_CO))
			return -EOPNOTSUPP;
		margin = (s32)req.arg;
		if (margin < BOREAS_SMU_CO_MIN || margin > BOREAS_SMU_CO_MAX)
			return -ERANGE;
		mb = &boreas_smu_psmu;
		command = boreas_smu_group->co_set_all_cmd;
		/* 16-bit two's complement, e.g. -22 = 0xffea */
		argument = (u32)margin & 0xffff;
		break;
	case BOREAS_SMU_GET_CO:
		if (!(boreas_smu_caps() & BOREAS_SMU_CAP_CO_READ))
			return -EOPNOTSUPP;
		/* (ccd << 28) | (core << 20), ccd 0..1, core slot 0..7 */
		if ((req.arg & ~0xf0f00000U) || (req.arg >> 28) > 1 ||
		    ((req.arg >> 20) & 0xf) > 7)
			return -ERANGE;
		mb = &boreas_smu_psmu;
		command = boreas_smu_group->co_get_cmd;
		argument = req.arg;
		sign_extend = true;
		break;
	default:
		return -EINVAL;
	}

	ret = boreas_smu_xfer(mb, command, argument, &req.status, &req.result);
	if (ret)
		return ret;
	if (sign_extend)
		req.result = (u32)(s32)(s16)(req.result & 0xffff);
	if (copy_to_user(user_req, &req, sizeof(req)))
		return -EFAULT;

	return 0;
}

static const struct file_operations boreas_smu_fops = {
	.owner = THIS_MODULE,
	.unlocked_ioctl = boreas_smu_ioctl,
	.compat_ioctl = compat_ptr_ioctl,
};

static struct miscdevice boreas_smu_device = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "boreas-smu",
	.fops = &boreas_smu_fops,
	.mode = 0600,
};

static int __init boreas_smu_detect_cpu(void)
{
	unsigned int i;

	if (boot_cpu_data.x86_vendor == X86_VENDOR_AMD) {
		for (i = 0; i < ARRAY_SIZE(boreas_smu_cpus); i++) {
			if (boreas_smu_cpus[i].family == boot_cpu_data.x86 &&
			    boreas_smu_cpus[i].model == boot_cpu_data.x86_model) {
				boreas_smu_group =
					&boreas_smu_groups[boreas_smu_cpus[i].group];
				boreas_smu_tuning = boreas_smu_cpus[i].tuning;
				boreas_smu_mp1.command = boreas_smu_group->command;
				boreas_smu_mp1.response = boreas_smu_group->response;
				boreas_smu_mp1.argument0 = boreas_smu_group->argument0;
				boreas_smu_psmu.command = boreas_smu_group->psmu_command;
				boreas_smu_psmu.response = boreas_smu_group->psmu_response;
				boreas_smu_psmu.argument0 = boreas_smu_group->psmu_argument0;
				return 0;
			}
		}
	}

	pr_info("unsupported CPU vendor %u family 0x%x model 0x%x, not loading\n",
		boot_cpu_data.x86_vendor, boot_cpu_data.x86,
		boot_cpu_data.x86_model);
	return -ENODEV;
}

static const char * __init boreas_smu_status_name(u32 status)
{
	switch (status) {
	case 0xff:
		return "failed";
	case 0xfe:
		return "unknown command";
	case 0xfd:
		return "rejected (prerequisite)";
	case 0xfc:
		return "busy";
	default:
		return "unrecognized response";
	}
}

static int __init boreas_smu_init(void)
{
	acpi_status acpi_ret;
	u32 response, version;
	int ret;

	BUILD_BUG_ON(sizeof(struct boreas_smu_req) != 32);
	BUILD_BUG_ON(BOREAS_SMU_IOC != 0xc0204274U);

	ret = boreas_smu_detect_cpu();
	if (ret)
		return ret;

	acpi_ret = acpi_get_handle(NULL, BOREAS_SMU_ACPI_PATH,
				   &boreas_smu_acpi_mutex);
	if (ACPI_FAILURE(acpi_ret)) {
		boreas_smu_acpi_mutex = NULL;
		if (!boreas_smu_group->no_bios_lock) {
			pr_info("no \\_SB.AM00 mutex, not loading\n");
			return -ENODEV;
		}
		pr_info("no \\_SB.AM00 mutex; this family's BIOS uses none for the mailbox, using the local lock only\n");
	}

	ret = boreas_smu_lock();
	if (ret) {
		pr_info("initial mailbox lock failed: %d, not loading\n", ret);
		return ret;
	}
	ret = amd_smn_read(0, boreas_smu_mp1.response, &response);
	boreas_smu_unlock();
	if (ret) {
		pr_info("initial mailbox response read failed, not loading\n");
		return -EIO;
	}
	pr_info("initial MP1 response: 0x%08x\n", response);

	ret = boreas_smu_xfer(&boreas_smu_mp1, BOREAS_SMU_VERSION_CMD, 1,
			      &response, &version);
	if (ret) {
		pr_info("SMU version query transport failed: %d, not loading\n", ret);
		return ret;
	}
	if (response != BOREAS_SMU_OK) {
		pr_info("SMU version query status 0x%08x (%s), not loading\n",
			response, boreas_smu_status_name(response));
		return -ENODEV;
	}

	pr_info("%s, family 0x%x model 0x%x, SMU %u.%u.%u\n",
		boreas_smu_group->name, boot_cpu_data.x86,
		boot_cpu_data.x86_model, (version >> 16) & 0xff,
		(version >> 8) & 0xff, version & 0xff);

	return misc_register(&boreas_smu_device);
}

static void __exit boreas_smu_exit(void)
{
	/*
	 * Preserve the current ceiling, limits and offset; unloading must not write to
	 * the SMU. The service writes the offset back to 0 when it stops.
	 */
	misc_deregister(&boreas_smu_device);
}

module_init(boreas_smu_init);
module_exit(boreas_smu_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Boreas AMD Ryzen SMU temperature ceiling and CPU tuning control");
MODULE_AUTHOR("Boreas project");
