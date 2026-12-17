import { mountConsole } from './bootstrap';
import './styles/global.css';

const root = document.getElementById('root');
if (!root) throw new Error('#root element missing from index.html');

void mountConsole(root);
