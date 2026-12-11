export function addTodo(todos, title, id) {
  const trimmedTitle = title.trim();

  if (!trimmedTitle) {
    throw new Error('Skriv inn en oppgave.');
  }

  if (trimmedTitle.length > 120) {
    throw new Error('Oppgaven kan ha maksimalt 120 tegn.');
  }

  return [...todos, { id, title: trimmedTitle, completed: false }];
}

export function toggleTodo(todos, id) {
  return todos.map((todo) => todo.id === id ? { ...todo, completed: !todo.completed } : todo);
}

export function deleteTodo(todos, id) {
  return todos.filter((todo) => todo.id !== id);
}
