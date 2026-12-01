import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import ts from 'typescript';
import { describe, expect, it } from 'vitest';
import { CORRESPONDENTS } from '../src/newsroom/correspondents';
import { AI_EDITOR } from '../src/newsroom/editorial';

describe('article correspondent roster', () => {
  it('matches the schema, the TypeScript union and the displayed roster', () => {
    const root = resolve(__dirname, '..');
    const schema = JSON.parse(readFileSync(resolve(root, 'newsroom/schemas/article.schema.json'), 'utf8'));
    const schemaIds: string[] = schema.properties.persona.properties.id.enum;
    const source = ts.createSourceFile(
      'news-types.ts',
      readFileSync(resolve(root, 'src/news-types.ts'), 'utf8'),
      ts.ScriptTarget.Latest,
      true,
    );
    const declaration = source.statements.find(
      (statement): statement is ts.TypeAliasDeclaration =>
        ts.isTypeAliasDeclaration(statement) && statement.name.text === 'PersonaId',
    );
    expect(declaration).toBeDefined();
    if (!declaration || !ts.isUnionTypeNode(declaration.type)) throw new Error('PersonaId must be a union');
    const typeIds = declaration.type.types.map((member) => {
      if (!ts.isLiteralTypeNode(member) || !ts.isStringLiteral(member.literal)) {
        throw new Error('PersonaId must contain only string literals');
      }
      return member.literal.text;
    });
    const displayedIds = CORRESPONDENTS.map(({ id }) => id);
    expect(new Set(displayedIds).size).toBe(5);
    expect(schemaIds.sort()).toEqual([...displayedIds].sort());
    expect(typeIds.sort()).toEqual([...displayedIds].sort());
    expect(displayedIds).not.toContain(AI_EDITOR.id);
  });
});
