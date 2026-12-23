// Launcher owns Python. A closed pipe also stops Node after a forced parent exit.
process.stdin.on("end", () => process.exit(0));
process.stdin.on("error", () => process.exit(1));
process.stdin.resume();
