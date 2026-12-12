import { Button as AriaButton, type ButtonProps } from 'react-aria-components';
import styles from './Button.module.css';

export type ButtonVariant = 'primary' | 'secondary' | 'quiet' | 'danger';

export function Button({ variant = 'secondary', className, ...props }: ButtonProps & { variant?: ButtonVariant }) {
  return <AriaButton {...props} className={`${styles.button} ${styles[variant]} ${className ?? ''}`} />;
}
