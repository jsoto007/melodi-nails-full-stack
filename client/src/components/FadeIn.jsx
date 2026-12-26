import React, { useEffect, useRef, useState } from 'react';

/**
 * Fades and slides its children in, one after another, once they scroll into view.
 * The animation is plain CSS (.fade-in-item in index.css), which also turns it off
 * for visitors who prefer reduced motion.
 */
export default function FadeIn({
  children,
  delayStep = 0.3,
  immediate = false,
  className = '',
  childClassName = '',
  as: Component = 'div',
  ...rest
}) {
  const containerRef = useRef(null);
  const [isShown, setIsShown] = useState(immediate || typeof IntersectionObserver === 'undefined');

  useEffect(() => {
    if (isShown) return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setIsShown(true);
    });
    observer.observe(containerRef.current);
    return () => observer.disconnect();
  }, [isShown]);

  // Content added after the first render (a notice, loaded results) must not wait its turn.
  const firstCountRef = useRef(React.Children.toArray(children).length);

  return (
    <Component ref={containerRef} className={className} {...rest}>
      {React.Children.toArray(children).map((child, index) => (
        <div
          key={child.key ?? index}
          className={`fade-in-item ${childClassName}`}
          data-shown={isShown}
          style={{
            animationDelay: `${index < firstCountRef.current ? index * delayStep : 0}s`,
          }}
        >
          {child}
        </div>
      ))}
    </Component>
  );
}
