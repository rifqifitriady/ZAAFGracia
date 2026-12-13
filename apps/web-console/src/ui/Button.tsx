import type { Ref } from 'react';
import { Button as AriaButton, type ButtonProps } from 'react-aria-components';
import styles from './Button.module.css';

export type ButtonVariant = 'primary' | 'secondary' | 'quiet' | 'danger';

export function Button({
  variant = 'secondary',
  className,
  ...props
}: ButtonProps & { variant?: ButtonVariant; ref?: Ref<HTMLButtonElement> }) {
  return <AriaButton {...props} className={`${styles.button} ${styles[variant]} ${className ?? ''}`} />;
}
