function isReactComponent(superClass) {
	return (
		(superClass?.type === "Identifier" &&
			["Component", "PureComponent"].includes(superClass.name)) ||
		(superClass?.type === "MemberExpression" &&
			superClass.object.type === "Identifier" &&
			superClass.object.name === "React" &&
			superClass.property.type === "Identifier" &&
			["Component", "PureComponent"].includes(superClass.property.name))
	);
}

function hasReturnValue(node, visitorKeys) {
	if (!node) return false;
	if (node.type === "ReturnStatement") return Boolean(node.argument);
	if (
		[
			"FunctionDeclaration",
			"FunctionExpression",
			"ArrowFunctionExpression",
			"ClassDeclaration",
			"ClassExpression",
		].includes(node.type)
	) {
		return false;
	}
	return (visitorKeys[node.type] ?? []).some((key) => {
		const value = node[key];
		return Array.isArray(value)
			? value.some((child) => hasReturnValue(child, visitorKeys))
			: hasReturnValue(value, visitorKeys);
	});
}

const reactRules = {
	rules: {
		"no-duplicate-props": {
			meta: {
				type: "problem",
				schema: [],
				messages: { duplicate: "Duplicate JSX property '{{name}}'." },
			},
			create(context) {
				const source = context.sourceCode;
				return {
					JSXOpeningElement(node) {
						const names = new Set();
						for (const attribute of node.attributes) {
							if (attribute.type !== "JSXAttribute") continue;
							const name = source.getText(attribute.name);
							if (names.has(name)) {
								context.report({
									node: attribute,
									messageId: "duplicate",
									data: { name },
								});
							}
							names.add(name);
						}
					},
				};
			},
		},
		"no-undefined-components": {
			meta: {
				type: "problem",
				schema: [],
				messages: { undefined: "JSX component '{{name}}' is not defined." },
			},
			create(context) {
				const source = context.sourceCode;
				return {
					JSXOpeningElement(node) {
						let name = node.name;
						const member = name.type === "JSXMemberExpression";
						while (name.type === "JSXMemberExpression") name = name.object;
						if (name.type !== "JSXIdentifier" || name.name === "this") return;
						if (!member && /^[a-z]/.test(name.name)) return;
						for (let scope = source.getScope(node); scope; scope = scope.upper) {
							if (scope.set.has(name.name)) return;
						}
						context.report({
							node: name,
							messageId: "undefined",
							data: { name: name.name },
						});
					},
				};
			},
		},
		"no-unescaped-text": {
			meta: {
				type: "suggestion",
				schema: [],
				messages: { unescaped: "Escape special characters in JSX text." },
			},
			create(context) {
				return {
					JSXText(node) {
						if (/[>}"']/.test(context.sourceCode.getText(node))) {
							context.report({ node, messageId: "unescaped" });
						}
					},
				};
			},
		},
		"render-returns-value": {
			meta: {
				type: "problem",
				schema: [],
				messages: {
					missing: "React component render methods must return a value.",
				},
			},
			create(context) {
				return {
					MethodDefinition(node) {
						const key = node.key;
						const isRender =
							!node.static &&
							!node.computed &&
							((key.type === "Identifier" && key.name === "render") ||
								(key.type === "Literal" && key.value === "render"));
						const parentClass = node.parent?.parent;
						if (
							isRender &&
							(parentClass?.type === "ClassDeclaration" ||
								parentClass?.type === "ClassExpression") &&
							isReactComponent(parentClass.superClass) &&
							!hasReturnValue(node.value.body, context.sourceCode.visitorKeys)
						) {
							context.report({ node: key, messageId: "missing" });
						}
					},
				};
			},
		},
	},
};

export default reactRules;
