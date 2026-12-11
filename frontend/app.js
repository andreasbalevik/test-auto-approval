import { addTodo, toggleTodo, deleteTodo } from './todos.js';

const form = document.querySelector('#todo-form');
const titleInput = document.querySelector('#todo-title');
const errorMessage = document.querySelector('#todo-error');
const list = document.querySelector('#todo-list');
const status = document.querySelector('#todo-status');
let todos = [];
let nextId = 1;

form.addEventListener('submit', (event) => {
  event.preventDefault();

  try {
    todos = addTodo(todos, titleInput.value, nextId++);
    titleInput.value = '';
    titleInput.removeAttribute('aria-invalid');
    errorMessage.hidden = true;
    renderTodos();
    status.textContent = 'Oppgaven er lagt til.';
  } catch (error) {
    errorMessage.textContent = error.message;
    errorMessage.hidden = false;
    titleInput.setAttribute('aria-invalid', 'true');
  }

  titleInput.focus();
});

function renderTodos() {
  list.replaceChildren(...todos.map(createTodoItem));
  document.querySelector('#empty-message').hidden = todos.length > 0;
}

function createTodoItem(todo) {
  const item = document.createElement('li');
  item.className = 'todo-item';
  const label = document.createElement('label');
  label.className = 'ds-label';
  label.dataset.weight = 'regular';
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.className = 'ds-input';
  checkbox.checked = todo.completed;
  const title = document.createElement('span');
  title.textContent = todo.title;
  label.append(checkbox, title);

  checkbox.addEventListener('change', () => {
    todos = toggleTodo(todos, todo.id);
    status.textContent = checkbox.checked ? 'Oppgaven er ferdig.' : 'Oppgaven er ikke ferdig.';
  });

  const deleteButton = document.createElement('button');
  deleteButton.type = 'button';
  deleteButton.className = 'ds-button';
  deleteButton.dataset.variant = 'tertiary';
  deleteButton.textContent = 'Slett';
  deleteButton.setAttribute('aria-label', `Slett oppgaven ${todo.title}`);
  deleteButton.addEventListener('click', () => {
    todos = deleteTodo(todos, todo.id);
    renderTodos();
    titleInput.focus();
    status.textContent = 'Oppgaven er slettet.';
  });

  item.append(label, deleteButton);

  return item;
}
