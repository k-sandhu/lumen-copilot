/* eslint-disable react-refresh/only-export-components */
import { createContext, useContext } from 'react';
import { Link, useLocation, useNavigate, type LinkProps } from 'react-router-dom';

interface TaskNavigation {
  href: string;
  navigate: (href: string) => void;
}

export const TaskNavigationContext = createContext<TaskNavigation | null>(null);

export function useTaskNavigate() {
  const embedded = useContext(TaskNavigationContext);
  const navigate = useNavigate();
  return embedded?.navigate ?? navigate;
}

export function TaskLink({
  to,
  activeForChildren = false,
  ...props
}: Omit<LinkProps, 'to' | 'onClick'> & {
  to: string;
  activeForChildren?: boolean;
}) {
  const embedded = useContext(TaskNavigationContext);
  const { pathname } = useLocation();
  const current = embedded?.href ?? pathname;
  const active = current === to || (activeForChildren && current.startsWith(`${to}/`));
  return (
    <Link
      {...props}
      to={to}
      aria-current={active ? 'page' : undefined}
      onClick={(event) => {
        if (
          embedded &&
          !props.target &&
          event.button === 0 &&
          !event.metaKey &&
          !event.altKey &&
          !event.ctrlKey &&
          !event.shiftKey
        ) {
          event.preventDefault();
          embedded.navigate(to);
        }
      }}
    />
  );
}
