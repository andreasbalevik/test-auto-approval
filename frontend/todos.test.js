import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { addTodo, toggleTodo, deleteTodo } from './todos.js';

describe('Oppgavelisten', () => {
  it('legger til oppgaven uten ekstra mellomrom og bevarer eksisterende oppgaver', () => {
    const existing = [{ id: 1, title: 'Første', completed: true }];
    const result = addTodo(existing, '  Neste oppgave  ', 2);
    assert.deepEqual(result, [...existing, { id: 2, title: 'Neste oppgave', completed: false }]);
    assert.equal(existing.length, 1);
  });

  it('godtar en oppgave på nøyaktig 120 tegn', () => {
    const title = 'a'.repeat(120);
    const result = addTodo([], title, 1);
    assert.equal(result[0].title, title);
  });

  it('avviser tomme og for lange oppgaver uten å endre listen', () => {
    const todos = [];
    assert.throws(() => addTodo(todos, '   ', 1), /Skriv inn/);
    assert.throws(() => addTodo(todos, 'a'.repeat(121), 1), /120 tegn/);
    assert.deepEqual(todos, []);
  });

  it('kan fullføre og gjenåpne én oppgave uten å endre andre', () => {
    const todos = addTodo(addTodo([], 'En', 1), 'To', 2);
    const completed = toggleTodo(todos, 1);
    assert.equal(completed[0].completed, true);
    assert.deepEqual(completed[1], todos[1]);
    assert.deepEqual(toggleTodo(completed, 1), todos);
  });

  it('sletter bare valgt oppgave selv når to oppgaver har samme tekst', () => {
    const todos = addTodo(addTodo([], 'Samme', 1), 'Samme', 2);
    assert.deepEqual(deleteTodo(todos, 1), [todos[1]]);
    assert.equal(todos.length, 2);
  });
});
