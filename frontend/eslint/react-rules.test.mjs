import assert from "node:assert/strict";
import test from "node:test";
import { Linter } from "eslint";
import reactRules from "./react-rules.mjs";

const linter = new Linter();
const config = [
	{
		languageOptions: { parserOptions: { ecmaFeatures: { jsx: true } } },
		plugins: { reactRules },
		rules: {
			"reactRules/no-duplicate-props": "error",
			"reactRules/no-undefined-components": "error",
			"reactRules/no-unescaped-text": "error",
			"reactRules/render-returns-value": "error",
		},
	},
];

function reportedRules(source) {
	return linter.verify(source, config).map((message) => message.ruleId);
}

test("checks duplicate JSX properties across spreads", () => {
	assert.deepEqual(
		reportedRules('const el = <div id="a" {...props} id="b" />;'),
		["reactRules/no-duplicate-props"],
	);
});

test("resolves JSX components in lexical scope and member expressions", () => {
	assert.deepEqual(
		reportedRules(
			"function View({ Item, ui }) { return <><Item /><ui.Button /><div /></>; }",
		),
		[],
	);
	assert.deepEqual(reportedRules("const el = <Missing.Part />;"), [
		"reactRules/no-undefined-components",
	]);
});

test("requires escaping special characters in JSX text", () => {
	assert.deepEqual(reportedRules("const el = <div>don't</div>;"), [
		"reactRules/no-unescaped-text",
	]);
	assert.deepEqual(reportedRules("const el = <div>don&apos;t</div>;"), []);
});

test("requires a return from class component render methods", () => {
	assert.deepEqual(
		reportedRules(
			"class View extends React.Component { render() { return null; } }",
		),
		[],
	);
	assert.deepEqual(
		reportedRules(
			"class View extends React.Component { render() { const fn = () => { return 1; }; } }",
		),
		["reactRules/render-returns-value"],
	);
	assert.deepEqual(reportedRules("class View { render() {} }"), []);
});
