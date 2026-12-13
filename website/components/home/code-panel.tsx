import { highlight } from 'fumadocs-core/highlight';
import { CodeBlock, Pre } from 'fumadocs-ui/components/codeblock';

/** A highlighted, copyable code block for the landing page (rendered at build time). */
export async function CodePanel({ code, lang, title }: { code: string; lang: string; title: string }) {
  const rendered = await highlight(code.trim(), {
    lang,
    themes: { light: 'github-light', dark: 'github-dark' },
    defaultColor: false, // CSS variables, switched by the theme like the docs code blocks
    components: {
      pre: (props) => (
        <CodeBlock title={title} className="my-0 h-full">
          <Pre {...props} />
        </CodeBlock>
      ),
    },
  });
  return rendered;
}
