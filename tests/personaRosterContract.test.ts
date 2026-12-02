import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import ts from 'typescript';
import { describe, expect, it } from 'vitest';
import { parse } from 'yaml';
import { CORRESPONDENTS } from '../src/newsroom/correspondents';
import { AI_EDITOR } from '../src/newsroom/editorial';

describe('article correspondent roster', () => {
  it('matches the configured roster, schema, TypeScript union and displayed roster', () => {
    const root = resolve(__dirname, '..');
    const config = parse(readFileSync(resolve(root, 'newsroom/personas.yaml'), 'utf8')) as {
      personas: { id: string; role?: string }[];
    };
    const configuredIds = config.personas.map(({ id }) => id);
    const configuredCorrespondents = config.personas
      .filter(({ role }) => role === undefined || role === 'correspondent')
      .map(({ id }) => id);
    const configuredEditors = config.personas.filter(({ role }) => role === 'editor').map(({ id }) => id);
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
    expect(configuredIds).toHaveLength(6);
    expect(new Set(configuredIds).size).toBe(6);
    expect(configuredCorrespondents).toHaveLength(5);
    expect(configuredEditors).toEqual([AI_EDITOR.id]);
    expect([...configuredIds].sort()).toEqual([...displayedIds, AI_EDITOR.id].sort());
    expect(new Set(displayedIds).size).toBe(5);
    expect(schemaIds.sort()).toEqual([...configuredCorrespondents].sort());
    expect(typeIds.sort()).toEqual([...configuredCorrespondents].sort());
    expect(displayedIds).not.toContain(AI_EDITOR.id);
  });
});
