import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const nextVitals = require("eslint-config-next/core-web-vitals");
const nextTypescript = require("eslint-config-next/typescript");

const eslintConfig = [
	{
		ignores: [
			".next/**",
			".next-dev/**",
			"out/**",
			"node_modules/**",
			"dashboard-design/**",
			"design/**",
			"next-env.d.ts",
		],
	},
	...nextVitals,
	...nextTypescript,
];

export default eslintConfig;
