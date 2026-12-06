/* ==========================================================================
   pvecenter — 网卡「IP 获取方式 + 网段」编辑块

   快速部署与自定义部署的**同一块**网络配置界面。抽出来只有一个理由：
   两边原先各写一份，规则就开始漂 —— 快速部署能选网段、能自动挑空闲地址，
   自定义部署却只能手填一个「192.168.1.10/24」并在另一处逐地址下拉里翻，
   同一个集群里两种填法。判定（池的适用范围）、联动（选网段顺带对齐网桥与
   VLAN）、兜底（没池就退回 DHCP）都收在这里，三个入口共用：
   快速部署、虚拟机自定义部署、容器自定义部署。

   交互（与「网络 → IP 地址池」里的定义一一对应）：

   * **IP 获取方式**：静态 / DHCP 两档；
   * **静态**：先选网段（只列本节点、本连接上有空余地址的池，且要与网卡的
     网桥 / VLAN 对得上），选中后自动把网桥与 VLAN 带过去，并预填该网段的
     第一个空闲地址（可改）；
   * **DHCP**：同样选网段 —— DHCP 服务器按二层网络发地址，「选网段」就是选
     VLAN / 网桥，这是唯一能控制「拿到哪个网段」的手段；选中同样对齐网桥与
     VLAN，并把这个池的 id 随请求下发，后端按池分配（见 app/ippool.py）；
   * 换节点 / 换 PVE 连接后，不再适用的选择会被清掉并重挑，不会出现「界面
     空着、状态里却还留着一个旧 id」这种提交后才发现的错。

   组件自己不做任何网络 IO：池清单由调用方查好传进来（同一个 queryKey，
   两个向导共用一份缓存）。
   ========================================================================== */

import { useCallback, useEffect, useMemo, useRef } from 'react';
import type { IpPoolStatus } from '../api/types';
import { fitsPools } from '../utils/ippool';
import { parseVlan } from '../utils/vlan';
import { Badge } from './ui/Badge';
import { Field, Input, SegmentedControl, Select } from './ui/Input';
import { useT } from '../i18n';

/** 网络地址的获取方式 */
export type IpMode = 'dhcp' | 'static';

/** 一张网卡在这块界面里需要的最小状态 */
export interface SegmentValue {
  /** 接入网桥；选网段时会被对齐 */
  bridge: string;
  /** VLAN 原始文本；选网段时会被对齐 */
  vlan: string;
  ipMode: IpMode;
  /** 静态地址（CIDR，如 192.168.1.10/24）；DHCP 时无意义 */
  ip: string;
  gateway: string;
  /** 选中的网段（IP 池 id） */
  poolId: string;
}

export interface NicSegmentFieldsProps {
  value: SegmentValue;
  /** 回写改动；可能同时带上 bridge / vlan（网段自带二层网络） */
  onChange: (patch: Partial<SegmentValue>) => void;
  /** 目标节点 / PVE 连接：池的适用范围判定要用 */
  node: string;
  connection?: string;
  /** 当前用户可见的全部池（未按网桥过滤） */
  pools: IpPoolStatus[];
  /** 池清单是否已到；未到时不做任何自动选择，避免先落一个再改 */
  ready: boolean;
  /** 池清单读取失败时的提示（透传到网段下拉的 hint） */
  poolError?: string;
  /**
   * 是否给这张网卡选网段。
   *
   * 快速部署的附加网卡不选（批量时它们只能是 DHCP，见 forceDhcp）。
   */
  showPool?: boolean;
  /** 批量场景的附加网卡：只能是 DHCP，用徽标说明原因 */
  forceDhcp?: boolean;
  /**
   * 地址由池按台分配（批量主网卡）：不渲染地址输入框。
   *
   * 快速部署也传 true —— 它的地址框摆在结果条里（与逐台地址同一套卡片）。
   */
  hideAddress?: boolean;
  /**
   * 即使不渲染地址输入框，也照常从池里预填第一个空闲地址。
   *
   * 快速部署用：用户看不到 / 改不了 IP，但提交需要一条具体地址；
   * 批量主网卡不能开 —— 那里每台要拿不同的地址，单个 ip 没有意义。
   */
  autoAssignAddress?: boolean;
  /**
   * 静态模式下列出**全部可用网段**（不只当前网桥上的）。
   *
   * 快速部署不单独选网桥：网段自带网桥 / VLAN，选了就把网卡对齐过去。
   * 默认关着 —— 自定义部署先选网桥再筛网段，行为保持不变。
   */
  allSegments?: boolean;
  /** 静态地址的校验错误 */
  ipError?: string;
  disabled?: boolean;
  /**
   * 一个可用网段都没有时是否自动退回 DHCP。
   *
   * 默认开 —— 用户对着一个选不出东西的静态下拉框是查不出原因的；但克隆模式
   * 之类「IP 列表只是覆盖项」的场景应当关掉，否则会把用户明确的静态设置改掉。
   */
  autoFallbackDhcp?: boolean;
  /**
   * 只跑自动选择、不渲染任何控件。
   *
   * 组件仍然挂着，池清单到达后自动挑网段、预填空闲地址、没池时退回 DHCP；
   * 界面只显示结果摘要。
   */
  autoOnly?: boolean;
  /**
   * 池存在但全部没有空闲地址时也退回 DHCP。
   *
   * 快速部署是「不让用户手调」的：静态却挑不出地址时，只能由系统改走 DHCP；
   * 自定义配置默认关着 —— 那里用户可以自己换池 / 手填地址。
   */
  autoFallbackDhcpOnFull?: boolean;
  /**
   * 「IP 获取方式」的呈现形式。
   *
   * 默认 `segmented`：两档紧凑分段控件，自定义向导里一行要放好几个字段，
   * 占位越少越好。`cards` 是给快速部署用的：那里这块就是主决定，卡片能带上
   * 「地址从哪来」一句说明，不至于让用户对着「静态 / DHCP」两个词猜。
   */
  modeVariant?: 'segmented' | 'cards';
  /** 卡片形态下每一档的说明（key 与 ipMode 对应） */
  modeHints?: Partial<Record<IpMode, string>>;
  /**
   * 静态模式里网段下拉下方的说明。
   *
   * 只覆盖静态分支：DHCP 那句讲的是「按二审网络对齐 + 服务器下发」，套到
   * 静态上会自相矛盾（快速部署原先就是这么显示）。不传则维持原文案。
   */
  staticHint?: string;
}

export function NicSegmentFields({
  value,
  onChange,
  node,
  connection,
  pools,
  ready,
  poolError,
  showPool = true,
  forceDhcp = false,
  hideAddress = false,
  autoAssignAddress = false,
  allSegments = false,
  ipError,
  disabled = false,
  autoFallbackDhcp = true,
  autoOnly = false,
  autoFallbackDhcpOnFull = false,
  modeVariant = 'segmented',
  modeHints,
  staticHint,
}: NicSegmentFieldsProps) {
  const t = useT();

  /* onChange 每次渲染都是新函数（父组件里的箭头函数），放进 effect 依赖会
     让自动选择在每次渲染后重跑一遍。用 ref 拿最新的，稳定住 effect。 */
  const changeRef = useRef(onChange);
  changeRef.current = onChange;
  const emit = useCallback((patch: Partial<SegmentValue>) => {
    changeRef.current(patch);
  }, []);

  /** 用户手动改过「获取方式」：不再自动退回 DHCP，否则会跟他的手选打架 */
  const modeTouchedRef = useRef(false);

  const vlan = parseVlan(value.vlan) ?? null;

  /* 静态可选的网段：要同时满足「网卡当前的网桥 / VLAN」「节点」「连接」。
     池没写网桥 / VLAN 时视为不限（见 utils/ippool 的取值约定）。 */
  const usablePools = useMemo(
    () => fitsPools(pools, { bridge: value.bridge, vlan, node, connection }),
    [pools, value.bridge, vlan, node, connection],
  );

  /* DHCP 可选的网段：**不按当前网桥 / VLAN 过滤** —— 用户正是要先选网段，再
     把网桥与 VLAN 对齐过去；按当前网桥过滤的话，挂在另一块桥上的网段根本选
     不到。节点与连接仍然要看：同一个 vmbr0 在不同节点上常常是不同网段。 */
  const segmentPools = useMemo(
    () => fitsPools(pools, { node, connection }),
    [pools, node, connection],
  );

  /* 静态可选的网段：allSegments（快速部署）时不按当前网桥过滤 —— 选网段
     会把网桥 / VLAN 一起带过去；自定义部署仍按当前网桥筛。 */
  const staticPools = allSegments ? segmentPools : usablePools;

  const poolOptions = useMemo(
    () => [
      { label: t('quickDeploy.selectPool'), value: '' },
      ...staticPools.map((p) => ({
        /* 池标了自己的 VLAN 就一并显示：同一个网桥下可能挂着好几个 VLAN 网段，
           只写「名称 · 子网」的话，两个池看起来像重复的 */
        label: `${t('quickDeploy.poolOption', {
          name: p.name,
          subnet: p.subnet,
          n: p.free_count,
        })}${p.vlan != null ? ` · ${t('ippool.colVlan')} ${p.vlan}` : ''}`,
        value: p.id,
      })),
    ],
    [staticPools, t],
  );

  /* 网段下拉只列真实网段：DHCP 的目的是「从某个网段拿地址」，摆一个「跟随网桥
     （不指定）」的默认项，等于允许一个语义上说不清的选择。 */
  const segmentOptions = useMemo(
    () =>
      segmentPools.map((p) => ({
        label: `${t('quickDeploy.segmentOption', {
          name: p.name,
          subnet: p.subnet,
        })}${p.vlan != null ? ` · ${t('ippool.colVlan')} ${p.vlan}` : ''}`,
        value: p.id,
      })),
    [segmentPools, t],
  );

  /** 把网段自带的二层网络带到网卡上（池没写 VLAN 时保留网卡当前值） */
  const linkOf = (pool: IpPoolStatus): Partial<SegmentValue> => ({
    bridge: pool.bridge || value.bridge,
    vlan: pool.vlan != null ? String(pool.vlan) : value.vlan,
  });

  const pickMode = (next: IpMode) => {
    modeTouchedRef.current = true;
    emit({ ipMode: next });
  };

  /* 目标节点还没落定时不做任何自动选择：此时「节点」这一层约束是空的，任何节点
     的池都算匹配，挑出来的很可能不属于用户真正要建的那台宿主机 —— 等节点到达
     还得再换一次，界面上就是「地址先出现、又跳成另一个」。等节点已知再挑，第一
     眼看到的就是最终结果。手动选择不受影响：下拉里照旧列出当前可见的池。 */
  const nodeKnown = Boolean((node || '').trim());

  /* 静态地址走「选池 + 预填」合一的路径（下面第 3 条）：拆成两条 effect 的话，
     中间会先渲染一帧「池已选中、地址还空着」，网络慢时这段空白格外明显。 */
  const staticManaged = value.ipMode === 'static' && showPool;

  /* --- 1. 换节点 / 换连接后，选中的池可能已经不适用：清掉，别让它假装还在 ---
     地址也一起清：它属于刚被丢掉的那个网段，留着会被当成「已填好」提交。
     静态由第 3 条统一处理（同一次提交里换成新的池与地址），这里跳过 —— 两条
     effect 都动 poolId 的话，会在同一帧里互相覆盖，反而多一次闪烁。 */
  useEffect(() => {
    if (!ready || !nodeKnown || staticManaged || !value.poolId) return;
    if (segmentPools.some((p) => p.id === value.poolId)) return;
    emit({ poolId: '', ip: '', gateway: '' });
  }, [ready, nodeKnown, staticManaged, value.poolId, segmentPools, emit]);

  /* --- 2. DHCP：没有「不指定」这一档，自动挑一个网段并对齐二层网络 ---
     已选但被后来的网桥 / 手改 VLAN 弄得对不上时，换到一个仍然匹配的；一个都不
     匹配就保留原选择（那是用户明确覆盖的，提交时用的仍是网桥 / VLAN 本身）。

     **不受 showPool 影响**：快速部署里附加网卡不显示网段下拉，但它们的 DHCP
     地址同样要落到某个网段上（否则 N 台机器的第二张网卡会去问外部 DHCP）。 */
  useEffect(() => {
    if (!ready || !nodeKnown || value.ipMode !== 'dhcp') return;
    if (segmentPools.length === 0) return;

    const fits = fitsPools(segmentPools, {
      bridge: value.bridge,
      vlan,
      node,
      connection,
    });

    if (value.poolId && segmentPools.some((p) => p.id === value.poolId)) {
      if (fits.length === 0 || fits.some((p) => p.id === value.poolId)) return;
      emit({ poolId: fits[0].id, ...linkOf(fits[0]) });
      return;
    }
    const pick = fits[0] ?? segmentPools[0];
    emit({ poolId: pick.id, ...linkOf(pick) });
  }, [
    ready,
    nodeKnown,
    value.ipMode,
    value.poolId,
    value.bridge,
    vlan,
    segmentPools,
    node,
    connection,
    emit,
    // linkOf 只读 value，不单列
    // eslint-disable-next-line react-hooks/exhaustive-deps
  ]);

  /* --- 3. 静态：一次算出「用哪个网段、地址填什么」，一次提交 ---
     池还适用就保留，否则按「有空闲地址的优先」重挑；换池时旧地址属于上一个
     网段，必须跟着换掉（新池没有空闲地址就留空，让用户自己填，或由第 4 条
     退回 DHCP）。用户手填过的地址在池未变时原样保留。 */
  useEffect(() => {
    if (!ready || !nodeKnown || !staticManaged) return;
    const keep = usablePools.find((p) => p.id === value.poolId);
    const target =
      keep ?? usablePools.find((p) => p.free_count > 0) ?? usablePools[0];
    if (!target) {
      /* 一个能用的网段都没有（换了网桥 / 池被删常见）：选中的那个也留不得，
         否则提交时会带着一个不属于当前二层网络的 pool_id，DHCP 还会按它去
         取地址。地址属于那个网段，一并清掉。 */
      if (value.poolId) emit({ poolId: '', ip: '', gateway: '' });
      return;
    }

    const patch: Partial<SegmentValue> = {};
    const switched = target.id !== value.poolId;
    if (switched) patch.poolId = target.id;

    if (!hideAddress || autoAssignAddress) {
      /* 换网段：旧地址属于上一个网段，必须一起换掉（新网段没有空闲地址就留空，
         由第 4 条退回 DHCP）；没换网段时只在地址还空着的时候预填一个，用户手填
         的地址与网关一律不覆盖。 */
      const next = switched || !value.ip.trim() ? target.free?.[0] : undefined;
      if (next) {
        if (value.ip !== next) patch.ip = next;
        const gw = target.gateway || value.gateway;
        if (value.gateway !== gw) patch.gateway = gw;
      } else if (switched) {
        if (value.ip) patch.ip = '';
        if (value.gateway) patch.gateway = '';
      }
    }

    if (Object.keys(patch).length === 0) return;
    emit(patch);
  }, [
    ready,
    nodeKnown,
    staticManaged,
    value.poolId,
    value.ip,
    value.gateway,
    hideAddress,
    usablePools,
    emit,
  ]);

  /* --- 4. 没有可用网段（没配 IP 池 / 池已满）：静态无从选起，退回 DHCP，
     而不是让用户对着空下拉框找原因。用户手动选过静态就不再干预。
     「池存在但全满」只在 autoFallbackDhcpOnFull（快速部署）时也退回。 --- */
  const noFreePool =
    usablePools.length > 0 &&
    !usablePools.some((pool) => pool.free_count > 0);
  useEffect(() => {
    if (!ready || !autoFallbackDhcp || modeTouchedRef.current) return;
    if (value.ipMode !== 'static') return;
    if (usablePools.length > 0 && !(autoFallbackDhcpOnFull && noFreePool)) return;
    emit({ ipMode: 'dhcp' });
  }, [
    ready,
    autoFallbackDhcp,
    autoFallbackDhcpOnFull,
    noFreePool,
    value.ipMode,
    usablePools,
    emit,
  ]);

  /* 自动模式下不渲染控件，但上面的 effect 一个都不能少 */
  if (autoOnly) return null;

  return (
    <>
      <div className={`dyn-row mt-12 nic-seg-mode${forceDhcp ? ' nic-seg-mode-wide' : ''}`}>
        <Field label={t('quickDeploy.labelIpMode')}>
          {forceDhcp ? (
            /* 附加网卡没有第二套池可分配，批量时只能是 DHCP：
               不给一个点不动的静态按钮，直接说清原因 */
            <div className="flex items-center gap-8 flex-wrap">
              <Badge variant="info">DHCP</Badge>
              <span className="fs-sm text-muted">{t('quickDeploy.batchDhcpOnly')}</span>
            </div>
          ) : modeVariant === 'cards' ? (
            <div
              className="nic-mode-cards"
              role="radiogroup"
              aria-label={t('quickDeploy.labelIpMode')}
            >
              {(
                [
                  { value: 'static', label: t('quickDeploy.ipModeStatic') },
                  { value: 'dhcp', label: 'DHCP' },
                ] as Array<{ value: IpMode; label: string }>
              ).map((option) => {
                const active = value.ipMode === option.value;
                return (
                  <button
                    key={option.value}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={disabled}
                    className={`nic-mode-card${active ? ' is-active' : ''}`}
                    onClick={() => pickMode(option.value)}
                  >
                    <span className="nic-mode-card-head">
                      <span className="nic-mode-radio" aria-hidden="true" />
                      <span className="nic-mode-card-title">{option.label}</span>
                    </span>
                    {modeHints?.[option.value] ? (
                      <span className="nic-mode-card-desc">
                        {modeHints[option.value]}
                      </span>
                    ) : null}
                  </button>
                );
              })}
            </div>
          ) : (
            <SegmentedControl<IpMode>
              value={value.ipMode}
              onChange={pickMode}
              ariaLabel={t('quickDeploy.labelIpMode')}
              options={[
                { label: t('quickDeploy.ipModeStatic'), value: 'static' },
                { label: 'DHCP', value: 'dhcp' },
              ]}
            />
          )}
        </Field>
      </div>

      {value.ipMode === 'static' ? (
        <div className={`dyn-row mt-12${hideAddress ? ' nic-seg-pool' : ''}`}>
          {showPool ? (
            <Select
              label={t('quickDeploy.labelPool')}
              value={value.poolId}
              disabled={disabled}
              onChange={(e) => {
                /* 池记着它属于哪个二层网络（网桥 + VLAN）：选中后把这两项一起带上，
                   省得用户再对一遍 —— 对不上的池本来也选不到（见 usablePools）。
                   地址随之清空，交给下面的自动预填按新网段重新取。 */
                const picked = staticPools.find((p) => p.id === e.target.value);
                emit({
                  poolId: e.target.value,
                  ip: '',
                  ...(picked ? linkOf(picked) : {}),
                });
              }}
              options={poolOptions}
              hint={
                poolError ||
                staticHint ||
                (allSegments
                  ? t('quickDeploy.segmentHint')
                  : t('quickDeploy.poolHint'))
              }
            />
          ) : null}
          {hideAddress ? null : (
            <>
              <Input
                label={t('quickDeploy.labelIp')}
                required
                value={value.ip}
                disabled={disabled}
                onChange={(e) => emit({ ip: e.target.value })}
                placeholder={t('quickDeploy.ipPlaceholder')}
                error={ipError}
                mono
              />
              <Input
                label={t('quickDeploy.labelGateway')}
                value={value.gateway}
                disabled={disabled}
                onChange={(e) => emit({ gateway: e.target.value })}
                placeholder={t('quickDeploy.gatewayPlaceholder')}
                mono
              />
            </>
          )}
        </div>
      ) : showPool && segmentPools.length > 0 ? (
        /* DHCP 也要能指定「从哪个网段拿地址」：DHCP 服务器按二层网络分地址，
           选网段就是选 VLAN / 网桥，也是唯一能控制「拿到哪个网段」的手段。
           池都没配时干脆不摆这个框，避免出现一个点不出任何东西的空壳。 */
        <div className={`dyn-row mt-12${hideAddress ? ' nic-seg-pool' : ''}`}>
          <Select
            label={t('quickDeploy.labelSegment')}
            value={value.poolId}
            disabled={disabled}
            onChange={(e) => {
              const picked = segmentPools.find((p) => p.id === e.target.value);
              emit({
                poolId: e.target.value,
                ...(picked ? linkOf(picked) : {}),
              });
            }}
            options={segmentOptions}
            hint={poolError || t('quickDeploy.segmentHint')}
          />
        </div>
      ) : null}
    </>
  );
}
