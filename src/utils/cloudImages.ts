/* ==========================================================================
   pvecenter — 官方 Cloud Images 下载地址

   唯一数据源：模板页「最佳实践」卡片与创建模板向导的「常用官方镜像」
   共用这一份，组件里不再另写 URL。纯参考信息，不随集群 / 连接变化，
   也不涉权限，因此放在前端随代码发版，不新增后端接口。

   约定：
   - 发行版名与版本号不翻译，只有按钮 / 说明走 i18n；
   - 尽量使用官方稳定别名地址（Ubuntu 的 current/、Debian 的 latest/、
     Rocky / Alma / CentOS Stream 的 latest 文件名），发新版时不用改代码；
   - 必须指向**未压缩**的 .img / .qcow2 —— PVE 的 download-url 不解压，
     后端也会直接拒绝 .xz / .gz 链接（见 backend/app/routers/storages.py）；
   - 每条都带 indexUrl 官方目录页，个别版本下线 / 改路径时仍能自己找；
   - **多下载通道**：每条镜像带 sources 数组，至少一条 ``official`` 通道，
     有可靠国内镜像时再补 ``cn`` 通道。用户可在弹窗里切换全局偏好
     （auto / cn / official），也可单条覆盖；``auto`` 优先国内源，没有就回落官方源；
   - 同一发行版内按**版本号从小到大**排列（旧版本在前、新版本在后）；
     没有版本号的滚动镜像（Tumbleweed / Arch）排在同组最后。
   ========================================================================== */
import type { OsFamilyKey } from './osFamily';

/** 下载通道：cn = 国内镜像源，official = 发行版官方源 */
export type CloudChannel = 'cn' | 'official';

/** 用户对下载通道的选择（auto = 优先国内源，没有则官方源） */
export type CloudChannelPref = 'auto' | CloudChannel;

export interface CloudImageSource {
  channel: CloudChannel;
  /** 来源展示名（不翻译）：阿里云镜像 / USTC 镜像 / 清华镜像 / 官方源 … */
  label: string;
  url: string;
  /** 该通道对应的目录页 */
  indexUrl: string;
}

export interface CloudImageEntry {
  /** 稳定标识，同时用作建议的模板名后缀（tmpl-<id>） */
  id: string;
  /** 复用模板列表的 OS 家族：logo 与筛选口径一致 */
  family: OsFamilyKey;
  /** 发行版专名，不翻译 */
  distro: string;
  /** 版本标题，不翻译 */
  release: string;
  /** 下载地址是官方「latest / current」滚动别名，而非固定版本文件 */
  rolling?: boolean;
  arch: string;
  format: 'qcow2' | 'img';
  /** 可用下载通道；第一项为默认通道（有国内源时国内源在前） */
  sources: CloudImageSource[];
  /** 镜像内置的默认 cloud-init 用户名（向导的「默认用户」预填用） */
  ciUser: string;
}

/** 国内源前缀常量（便于统一维护，域名已实测可达） */
const TUNA = 'https://mirrors.tuna.tsinghua.edu.cn';
const USTC = 'https://mirrors.ustc.edu.cn';
const ALIYUN = 'https://mirrors.aliyun.com';
const NJU = 'https://mirrors.nju.edu.cn';

const official = (url: string, indexUrl: string): CloudImageSource => ({
  channel: 'official',
  label: '官方源',
  url,
  indexUrl,
});

const cn = (label: string, url: string, indexUrl: string): CloudImageSource => ({
  channel: 'cn',
  label,
  url,
  indexUrl,
});

export const CLOUD_IMAGES: readonly CloudImageEntry[] = [
  {
    id: 'ubuntu-2004',
    family: 'ubuntu',
    distro: 'Ubuntu',
    release: '20.04 LTS',
    rolling: true,
    arch: 'amd64',
    format: 'img',
    sources: [
      cn('清华镜像', `${TUNA}/ubuntu-cloud-images/focal/current/focal-server-cloudimg-amd64.img`, `${TUNA}/ubuntu-cloud-images/focal/current/`),
      cn('USTC 镜像', `${USTC}/ubuntu-cloud-images/focal/current/focal-server-cloudimg-amd64.img`, `${USTC}/ubuntu-cloud-images/focal/current/`),
      official(`https://cloud-images.ubuntu.com/focal/current/focal-server-cloudimg-amd64.img`, `https://cloud-images.ubuntu.com/focal/current/`),
    ],
    ciUser: 'ubuntu',
  },
  {
    id: 'ubuntu-2204',
    family: 'ubuntu',
    distro: 'Ubuntu',
    release: '22.04 LTS',
    rolling: true,
    arch: 'amd64',
    format: 'img',
    sources: [
      cn('清华镜像', `${TUNA}/ubuntu-cloud-images/jammy/current/jammy-server-cloudimg-amd64.img`, `${TUNA}/ubuntu-cloud-images/jammy/current/`),
      cn('USTC 镜像', `${USTC}/ubuntu-cloud-images/jammy/current/jammy-server-cloudimg-amd64.img`, `${USTC}/ubuntu-cloud-images/jammy/current/`),
      official(`https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img`, `https://cloud-images.ubuntu.com/jammy/current/`),
    ],
    ciUser: 'ubuntu',
  },
  {
    id: 'ubuntu-2404',
    family: 'ubuntu',
    distro: 'Ubuntu',
    release: '24.04 LTS',
    rolling: true,
    arch: 'amd64',
    format: 'img',
    sources: [
      cn('清华镜像', `${TUNA}/ubuntu-cloud-images/noble/current/noble-server-cloudimg-amd64.img`, `${TUNA}/ubuntu-cloud-images/noble/current/`),
      cn('USTC 镜像', `${USTC}/ubuntu-cloud-images/noble/current/noble-server-cloudimg-amd64.img`, `${USTC}/ubuntu-cloud-images/noble/current/`),
      official(`https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img`, `https://cloud-images.ubuntu.com/noble/current/`),
    ],
    ciUser: 'ubuntu',
  },
  {
    id: 'ubuntu-2604',
    family: 'ubuntu',
    distro: 'Ubuntu',
    release: '26.04 LTS',
    rolling: true,
    arch: 'amd64',
    format: 'img',
    sources: [
      cn('清华镜像', `${TUNA}/ubuntu-cloud-images/resolute/current/resolute-server-cloudimg-amd64.img`, `${TUNA}/ubuntu-cloud-images/resolute/current/`),
      cn('USTC 镜像', `${USTC}/ubuntu-cloud-images/resolute/current/resolute-server-cloudimg-amd64.img`, `${USTC}/ubuntu-cloud-images/resolute/current/`),
      official(`https://cloud-images.ubuntu.com/resolute/current/resolute-server-cloudimg-amd64.img`, `https://cloud-images.ubuntu.com/resolute/current/`),
    ],
    ciUser: 'ubuntu',
  },
  {
    id: 'debian-11',
    family: 'debian',
    distro: 'Debian',
    release: '11 (Bullseye)',
    rolling: true,
    arch: 'amd64',
    format: 'qcow2',
    sources: [
      official(`https://cloud.debian.org/images/cloud/bullseye/latest/debian-11-genericcloud-amd64.qcow2`, `https://cloud.debian.org/images/cloud/bullseye/latest/`),
    ],
    ciUser: 'debian',
  },
  {
    id: 'debian-12',
    family: 'debian',
    distro: 'Debian',
    release: '12 (Bookworm)',
    rolling: true,
    arch: 'amd64',
    format: 'qcow2',
    sources: [
      official(`https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-amd64.qcow2`, `https://cloud.debian.org/images/cloud/bookworm/latest/`),
    ],
    ciUser: 'debian',
  },
  {
    id: 'debian-13',
    family: 'debian',
    distro: 'Debian',
    release: '13 (Trixie)',
    rolling: true,
    arch: 'amd64',
    format: 'qcow2',
    sources: [
      official(`https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2`, `https://cloud.debian.org/images/cloud/trixie/latest/`),
    ],
    ciUser: 'debian',
  },
  {
    id: 'rocky-8',
    family: 'rocky',
    distro: 'Rocky Linux',
    release: '8',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/rockylinux/8/images/x86_64/Rocky-8-GenericCloud-Base.latest.x86_64.qcow2`, `${ALIYUN}/rockylinux/8/images/x86_64/`),
      official(`https://download.rockylinux.org/pub/rocky/8/images/x86_64/Rocky-8-GenericCloud-Base.latest.x86_64.qcow2`, `https://download.rockylinux.org/pub/rocky/8/images/x86_64/`),
    ],
    ciUser: 'rocky',
  },
  {
    id: 'rocky-9',
    family: 'rocky',
    distro: 'Rocky Linux',
    release: '9',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/rockylinux/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2`, `${ALIYUN}/rockylinux/9/images/x86_64/`),
      official(`https://download.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2`, `https://download.rockylinux.org/pub/rocky/9/images/x86_64/`),
    ],
    ciUser: 'rocky',
  },
  {
    id: 'rocky-10',
    family: 'rocky',
    distro: 'Rocky Linux',
    release: '10',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/rockylinux/10/images/x86_64/Rocky-10-GenericCloud-Base.latest.x86_64.qcow2`, `${ALIYUN}/rockylinux/10/images/x86_64/`),
      official(`https://download.rockylinux.org/pub/rocky/10/images/x86_64/Rocky-10-GenericCloud-Base.latest.x86_64.qcow2`, `https://download.rockylinux.org/pub/rocky/10/images/x86_64/`),
    ],
    ciUser: 'rocky',
  },
  {
    id: 'alma-8',
    family: 'alma',
    distro: 'AlmaLinux',
    release: '8',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/almalinux/8/cloud/x86_64/images/AlmaLinux-8-GenericCloud-latest.x86_64.qcow2`, `${ALIYUN}/almalinux/8/cloud/x86_64/images/`),
      official(`https://repo.almalinux.org/almalinux/8/cloud/x86_64/images/AlmaLinux-8-GenericCloud-latest.x86_64.qcow2`, `https://repo.almalinux.org/almalinux/8/cloud/x86_64/images/`),
    ],
    ciUser: 'almalinux',
  },
  {
    id: 'alma-9',
    family: 'alma',
    distro: 'AlmaLinux',
    release: '9',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/almalinux/9/cloud/x86_64/images/AlmaLinux-9-GenericCloud-latest.x86_64.qcow2`, `${ALIYUN}/almalinux/9/cloud/x86_64/images/`),
      official(`https://repo.almalinux.org/almalinux/9/cloud/x86_64/images/AlmaLinux-9-GenericCloud-latest.x86_64.qcow2`, `https://repo.almalinux.org/almalinux/9/cloud/x86_64/images/`),
    ],
    ciUser: 'almalinux',
  },
  {
    id: 'alma-10',
    family: 'alma',
    distro: 'AlmaLinux',
    release: '10',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/almalinux/10/cloud/x86_64/images/AlmaLinux-10-GenericCloud-latest.x86_64.qcow2`, `${ALIYUN}/almalinux/10/cloud/x86_64/images/`),
      official(`https://repo.almalinux.org/almalinux/10/cloud/x86_64/images/AlmaLinux-10-GenericCloud-latest.x86_64.qcow2`, `https://repo.almalinux.org/almalinux/10/cloud/x86_64/images/`),
    ],
    ciUser: 'almalinux',
  },
  {
    id: 'centos-7',
    family: 'centos',
    distro: 'CentOS',
    release: '7 (2211)',
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      official('https://cloud.centos.org/centos/7/images/CentOS-7-x86_64-GenericCloud.qcow2', 'https://cloud.centos.org/centos/7/images/'),
    ],
    ciUser: 'centos',
  },
  {
    id: 'centos-stream-8',
    family: 'centos',
    distro: 'CentOS Stream',
    release: '8',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      official(`https://cloud.centos.org/centos/8-stream/x86_64/images/CentOS-Stream-GenericCloud-8-latest.x86_64.qcow2`, `https://cloud.centos.org/centos/8-stream/x86_64/images/`),
    ],
    ciUser: 'cloud-user',
  },
  {
    id: 'centos-stream-9',
    family: 'centos',
    distro: 'CentOS Stream',
    release: '9',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      official(`https://cloud.centos.org/centos/9-stream/x86_64/images/CentOS-Stream-GenericCloud-9-latest.x86_64.qcow2`, `https://cloud.centos.org/centos/9-stream/x86_64/images/`),
    ],
    ciUser: 'cloud-user',
  },
  {
    id: 'centos-stream-10',
    family: 'centos',
    distro: 'CentOS Stream',
    release: '10',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      official(`https://cloud.centos.org/centos/10-stream/x86_64/images/CentOS-Stream-GenericCloud-10-latest.x86_64.qcow2`, `https://cloud.centos.org/centos/10-stream/x86_64/images/`),
    ],
    ciUser: 'cloud-user',
  },
  {
    id: 'fedora-44',
    family: 'fedora',
    distro: 'Fedora',
    release: '44',
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/fedora/releases/44/Cloud/x86_64/images/Fedora-Cloud-Base-Generic-44-1.7.x86_64.qcow2`, `${ALIYUN}/fedora/releases/44/Cloud/x86_64/images/`),
      official(`https://dl.fedoraproject.org/pub/fedora/linux/releases/44/Cloud/x86_64/images/Fedora-Cloud-Base-Generic-44-1.7.x86_64.qcow2`, `https://dl.fedoraproject.org/pub/fedora/linux/releases/44/Cloud/x86_64/images/`),
    ],
    ciUser: 'fedora',
  },
  {
    id: 'fedora-45',
    family: 'fedora',
    distro: 'Fedora',
    release: '45',
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/fedora/releases/45/Cloud/x86_64/images/Fedora-Cloud-Base-Generic-45-1.4.x86_64.qcow2`, `${ALIYUN}/fedora/releases/45/Cloud/x86_64/images/`),
      official(`https://dl.fedoraproject.org/pub/fedora/linux/releases/45/Cloud/x86_64/images/Fedora-Cloud-Base-Generic-45-1.4.x86_64.qcow2`, `https://dl.fedoraproject.org/pub/fedora/linux/releases/45/Cloud/x86_64/images/`),
    ],
    ciUser: 'fedora',
  },
  {
    id: 'opensuse-leap-156',
    family: 'suse',
    distro: 'openSUSE Leap',
    release: '15.6',
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      official(`https://download.opensuse.org/repositories/Cloud:/Images:/Leap_15.6/images/openSUSE-Leap-15.6.x86_64-NoCloud.qcow2`, 'https://download.opensuse.org/repositories/Cloud:/Images:/Leap_15.6/images/'),
    ],
    ciUser: 'opensuse',
  },
  {
    id: 'opensuse-tumbleweed',
    family: 'suse',
    distro: 'openSUSE Tumbleweed',
    release: 'Minimal VM (Cloud)',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('南大镜像', `${NJU}/opensuse/tumbleweed/appliances/openSUSE-Tumbleweed-Minimal-VM.x86_64-Cloud.qcow2`, `${NJU}/opensuse/tumbleweed/appliances/`),
      official(`https://download.opensuse.org/tumbleweed/appliances/openSUSE-Tumbleweed-Minimal-VM.x86_64-Cloud.qcow2`, 'https://download.opensuse.org/tumbleweed/appliances/'),
    ],
    ciUser: 'opensuse',
  },
  {
    id: 'alpine-324',
    family: 'alpine',
    distro: 'Alpine Linux',
    release: '3.24',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/alpine/v3.24/releases/cloud/alpine-3.24.4-x86_64-cloudinit-r0.qcow2`, `${ALIYUN}/alpine/v3.24/releases/cloud/`),
      cn('USTC 镜像', `${USTC}/alpine/v3.24/releases/cloud/alpine-3.24.4-x86_64-cloudinit-r0.qcow2`, `${USTC}/alpine/v3.24/releases/cloud/`),
      official(`https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/cloud/alpine-3.24.4-x86_64-cloudinit-r0.qcow2`, `https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/cloud/`),
    ],
    ciUser: 'alpine',
  },
  {
    id: 'alpine-325',
    family: 'alpine',
    distro: 'Alpine Linux',
    release: '3.25',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('阿里云镜像', `${ALIYUN}/alpine/v3.25/releases/cloud/alpine-3.25.1-x86_64-cloudinit-r0.qcow2`, `${ALIYUN}/alpine/v3.25/releases/cloud/`),
      cn('USTC 镜像', `${USTC}/alpine/v3.25/releases/cloud/alpine-3.25.1-x86_64-cloudinit-r0.qcow2`, `${USTC}/alpine/v3.25/releases/cloud/`),
      official(`https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/cloud/alpine-3.25.1-x86_64-cloudinit-r0.qcow2`, `https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/cloud/`),
    ],
    ciUser: 'alpine',
  },
  {
    id: 'arch-cloud',
    family: 'arch',
    distro: 'Arch Linux',
    release: 'Cloud Image',
    rolling: true,
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      cn('清华镜像', `${TUNA}/archlinux/images/latest/Arch-Linux-x86_64-cloudimg.qcow2`, `${TUNA}/archlinux/images/latest/`),
      cn('USTC 镜像', `${USTC}/archlinux/images/latest/Arch-Linux-x86_64-cloudimg.qcow2`, `${USTC}/archlinux/images/latest/`),
      official(`https://geo.mirror.pkgbuild.com/images/latest/Arch-Linux-x86_64-cloudimg.qcow2`, 'https://geo.mirror.pkgbuild.com/images/latest/'),
    ],
    ciUser: 'arch',
  },
  {
    id: 'opencloudos-96',
    family: 'opencloudos',
    distro: 'OpenCloudOS',
    release: '9.6 (20261109)',
    arch: 'x86_64',
    format: 'qcow2',
    sources: [
      official('https://mirrors.opencloudos.tech/opencloudos/9/images/qcow2/x86_64/20261109.0/OpenCloudOS-GenericCloud-9.6-20261109.0.x86_64.qcow2', 'https://mirrors.opencloudos.tech/opencloudos/9/images/qcow2/x86_64/'),
    ],
    ciUser: 'opencloudos',
  },];

/** 按家族分组，保持 CLOUD_IMAGES 里的出现顺序（同组内版本号从小到大）。
 *  数组本身已按版本号升序排好；这里再按 release 里的版本号做一次稳定排序，
 *  避免以后新增条目时插错位置。没有版本号的滚动镜像（Tumbleweed / Arch）
 *  排在同组最后。 */
function versionKey(release: string): number[] | null {
  const match = /(\d+(?:\.\d+)*)/.exec(release);
  if (!match) return null;
  return match[1].split('.').map((part) => Number(part));
}

function compareVersions(a: CloudImageEntry, b: CloudImageEntry): number {
  const ka = versionKey(a.release);
  const kb = versionKey(b.release);
  if (!ka && !kb) return 0;
  if (!ka) return 1;
  if (!kb) return -1;
  const len = Math.max(ka.length, kb.length);
  for (let i = 0; i < len; i += 1) {
    const diff = (ka[i] ?? 0) - (kb[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

export function groupCloudImages(): Array<{
  family: OsFamilyKey;
  entries: CloudImageEntry[];
}> {
  const groups: Array<{ family: OsFamilyKey; entries: CloudImageEntry[] }> = [];
  for (const entry of CLOUD_IMAGES) {
    const last = groups[groups.length - 1];
    if (last && last.family === entry.family) last.entries.push(entry);
    else groups.push({ family: entry.family, entries: [entry] });
  }
  for (const group of groups) {
    group.entries.sort(compareVersions);
  }
  return groups;
}

/** 选中的全局通道偏好存在 localStorage（跨设备不共享，纯展示偏好） */
const CHANNEL_PREF_KEY = 'pve_cloud_channel';

export function readChannelPref(): CloudChannelPref {
  try {
    const raw = window.localStorage.getItem(CHANNEL_PREF_KEY);
    if (raw === 'cn' || raw === 'official' || raw === 'auto') return raw;
  } catch {
    /* 隐私模式 */
  }
  return 'auto';
}

export function writeChannelPref(pref: CloudChannelPref): void {
  try {
    window.localStorage.setItem(CHANNEL_PREF_KEY, pref);
  } catch {
    /* 隐私模式 */
  }
}

/** 某条镜像是否提供国内源 */
export function hasCnSource(entry: CloudImageEntry): boolean {
  return entry.sources.some((s) => s.channel === 'cn');
}

/**
 * 按通道偏好为一条镜像选出生效的下载源。
 *
 * - ``cn``       → 国内源；没有国内源时回落官方源（不做静默失败）
 * - ``official`` → 官方源
 * - ``auto``     → 优先国内源，没有则官方源
 * 指定通道不存在时一律回落到 sources[0]，保证永远返回一条有效来源。
 */
export function pickSource(
  entry: CloudImageEntry,
  pref: CloudChannelPref = readChannelPref(),
  overrideLabel?: string,
): CloudImageSource {
  if (overrideLabel) {
    const hit = entry.sources.find((s) => s.label === overrideLabel);
    if (hit) return hit;
  }
  if (pref === 'official') {
    return entry.sources.find((s) => s.channel === 'official') ?? entry.sources[0];
  }
  if (pref === 'cn' || pref === 'auto') {
    const hit = entry.sources.find((s) => s.channel === 'cn');
    if (hit) return hit;
  }
  return entry.sources.find((s) => s.channel === 'official') ?? entry.sources[0];
}

/** 由镜像文件名 / 下载地址推测镜像内置的 cloud-init 默认用户名。
 *
 * 模板向导选「已有镜像」或手贴直链时没有官方预设可查，只能按文件名里的发行版
 * 关键字给一个建议值；认不出返回空串，由用户自己填（不要无条件退回 ubuntu）。
 * 顺序有意义：更具体的词先匹配。
 */
const CI_USER_RULES: Array<[RegExp, string]> = [
  [/opencloudos|open\s*cloud\s*os/i, 'opencloudos'],
  [/alpine/i, 'alpine'],
  [/almalinux|\balma\b/i, 'almalinux'],
  [/rocky/i, 'rocky'],
  [/centos[_-]?stream|centos-stream/i, 'cloud-user'],
  [/centos/i, 'centos'],
  [/ubuntu/i, 'ubuntu'],
  [/debian/i, 'debian'],
  [/fedora/i, 'fedora'],
  [/open\s*suse|suse|sles/i, 'opensuse'],
  [/arch[\s_-]*linux|archlinux|arch-cloud/i, 'arch'],
  [/oracle/i, 'opc'],
  [/kylin|麒麟/i, 'kylin'],
  [/openeuler|open\s*euler/i, 'openeuler'],
];

export function guessCiUser(text: string | null | undefined): string {
  const raw = String(text ?? '').trim();
  if (!raw) return '';
  for (const [re, user] of CI_USER_RULES) {
    if (re.test(raw)) return user;
  }
  return '';
}
