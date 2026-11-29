/* ==========================================================================
   pvecenter — 首屏包体预算（P2-4）

   为什么需要它：路由级 JS 已经分包，但**全局样式**仍是单文件，任何一次「顺手
   加几行 CSS」都会直接进首屏；而首屏体积只能靠人肉看构建日志，没人会天天看。
   这里把「首屏必须加载的静态资源」的 gzip 体积做成硬门槛，超了就构建失败。

   首屏口径：
     · index-*.css                 全局样式（尚未按域拆分，见 P2-5）；
     · index-*.js                  应用外壳与路由表；
     · react-* / query-* / i18n-*  外壳依赖（首屏必需）。

   不把 charts / console / 各页面 chunk 算进来：它们按需加载，不该为首屏预算
   负责。阈值是**回归门槛**，不是目标值 —— P2 的目标（CSS 25KB / JS 180KB）
   在样式拆分完成后另行收紧。
   ========================================================================== */

import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { gzipSync } from 'node:zlib';
import { join } from 'node:path';

const DIST = join(process.cwd(), 'dist', 'assets');

/** 单个文件 gzip 后的 KB */
function gzipKb(path) {
  return gzipSync(readFileSync(path)).length / 1024;
}

function sum(pattern) {
  const files = readdirSync(DIST).filter((name) => pattern.test(name));
  return files.reduce(
    (acc, name) => {
      const kb = gzipKb(join(DIST, name));
      acc.kb += kb;
      acc.files.push(`${name} ${kb.toFixed(1)}KB`);
      return acc;
    },
    { kb: 0, files: [] },
  );
}

if (!existsSync(DIST)) {
  console.error('✗ 找不到 dist/assets：先跑 npm run build');
  process.exit(1);
}

// 当前阈值：CSS 60KB / JS 190KB（gzip）。P2-5 已把官网与工作流样式随路由拆分，
// 首屏 CSS 从 66.7KB 降到约 54.8KB；再往下要拆 components.css / layout.css。
const BUDGETS = [
  { label: '首屏 CSS', pattern: /^index-.*\.css$/, limit: 60 },
  { label: '首屏 JS', pattern: /^(index|react|query|i18n)-.*\.js$/, limit: 190 },
];

let failed = false;
for (const { label, pattern, limit } of BUDGETS) {
  const { kb, files } = sum(pattern);
  const detail = files.length ? files.join('、') : '无匹配文件';
  if (kb > limit) {
    failed = true;
    console.error(`✗ ${label} gzip ${kb.toFixed(1)}KB 超出预算 ${limit}KB（${detail}）`);
  } else {
    console.log(`✓ ${label} gzip ${kb.toFixed(1)}KB / ${limit}KB（${detail}）`);
  }
}

if (failed) {
  console.error('包体预算未通过：先确认新增资源是否真的要在首屏加载。');
  process.exit(1);
}
