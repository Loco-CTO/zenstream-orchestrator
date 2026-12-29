import react from "@eslint-react/eslint-plugin";
import jsxAccessibility from "@htmlacademy/eslint-plugin-jsx-a11y";
import next from "@next/eslint-plugin-next";
import imports from "eslint-plugin-import-x";
import hooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";
import reactRules from "./eslint/react-rules.mjs";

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
	{
		files: ["**/*.{js,jsx,mjs,ts,tsx,mts,cts}"],
		languageOptions: {
			globals: { ...globals.browser, ...globals.node },
			parserOptions: { ecmaFeatures: { jsx: true } },
		},
	},
	next.configs["core-web-vitals"],
	hooks.configs.flat.recommended,
	{
		plugins: {
			"@eslint-react": react,
			"jsx-a11y": jsxAccessibility,
			import: imports,
			"react-rules": reactRules,
		},
		rules: {
			"@eslint-react/no-missing-key": "error",
			"@eslint-react/no-missing-component-display-name": "error",
			"@eslint-react/jsx-no-comment-textnodes": "error",
			"@eslint-react/jsx-no-children-prop": "error",
			"@eslint-react/jsx-no-children-prop-with-children": "error",
			"@eslint-react/no-direct-mutation-state": "error",
			"@eslint-react/no-component-will-mount": "error",
			"@eslint-react/no-component-will-receive-props": "error",
			"@eslint-react/no-component-will-update": "error",
			"@eslint-react/dom-no-find-dom-node": "error",
			"@eslint-react/dom-no-render-return-value": "error",
			"@eslint-react/dom-no-dangerously-set-innerhtml-with-children": "error",
			"react-rules/no-duplicate-props": "error",
			"react-rules/no-undefined-components": "error",
			"react-rules/no-unescaped-text": "error",
			"react-rules/render-returns-value": "error",
			"no-restricted-syntax": [
				"error",
				{
					selector: "JSXAttribute[name.name='ref'] > Literal",
					message: "Use a callback or object ref.",
				},
				{
					selector:
						"MemberExpression[object.type='ThisExpression'][property.name='refs']",
					message: "Use a callback or object ref.",
				},
				{
					selector:
						"CallExpression[callee.object.type='ThisExpression'][callee.property.name='isMounted']",
					message: "Track component lifecycle explicitly.",
				},
			],
			"import/no-anonymous-default-export": "warn",
			"jsx-a11y/alt-text": ["warn", { elements: ["img"], img: ["Image"] }],
			"jsx-a11y/aria-props": "warn",
			"jsx-a11y/aria-proptypes": "warn",
			"jsx-a11y/aria-unsupported-elements": "warn",
			"jsx-a11y/role-has-required-aria-props": "warn",
			"jsx-a11y/role-supports-aria-props": "warn",
		},
	},
	...tseslint.configs.recommended,
	{
		rules: {
			"@typescript-eslint/no-unused-vars": "warn",
			"@typescript-eslint/no-unused-expressions": "warn",
		},
	},
];

export default eslintConfig;
