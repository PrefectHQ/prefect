import { htmlLabels } from "@mermaid-js/plugin-html-labels";
import { math } from "@mermaid-js/plugin-math";
import mermaid from "mermaid";

await mermaid.registerPlugins([htmlLabels, math]);

export default mermaid;
